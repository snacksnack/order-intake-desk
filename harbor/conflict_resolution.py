"""Resolve submission conflicts from evidence (PRD section 16, NF-07; RC1-777, ADR 0028).

A conflict means the destination's answers about one approved order disagree. This module settles one only when the
evidence proves what happened, never on a person's say-so:

- **Created, or unresolved.** The only outcome a resolution can record is "created": a fresh lookup by external
  reference found order O and its receipt verifies against the target intent's exact command, hash and dataset. There
  is no "not created" outcome: a lookup that finds nothing proves nothing, at any age. Everything else stays open.
- **The proof matrix** (ADR 0028 section 1). With fresh verified proof of O, a REJECTED answer is set aside as
  contradicted (CREATED_AND_REJECTED), a receipt of O that does not verify is set aside (RECEIPTS_DISAGREE), and a
  receipt that does not verify and names another order ID is set aside as not the order for this reference
  (ORDER_IDS_DIFFER): the destination keeps one order per dataset and external reference (ADR 0012), and every intent
  for the PO shares that reference. Two verified receipts naming different orders contradict that guarantee and stay
  unresolved. Nothing is deleted or rewritten; each answer gets a recorded role.
- **Conservative scope.** Only a conflict on the PO's single live intent resolves: no other intent may be open or
  claim an order, and a rejected or reopened target stays unresolved (ADR 0022's reopening is unchanged).
- **What a resolution does.** On an intent still in flight it confirms the intent by the proof, moves the case
  `submission_hold` (or submitting, outcome_unknown) -> `submitted` and finishes its submit job, sending nothing. On
  an already confirmed intent it records the adjudication and changes no state. It never reopens a case, resumes a
  hold for dispatch, lifts a pause, mints a key or releases the PO.

**Verification** is a separate, lookup-only job (`harbor.conflict_verify`) with one budget per episode: at most
MAX_LOOKUPS lookups within one 30-minute window, shared by every actor and request. No automatic renewal: a person may
open a new episode (`renew`) only after the previous window has closed.

Requests: `verify`, `renew` and `resolve` need `admin.operate`; `state` needs `case.read`. Every one is scope-checked;
another scope's intent is 404. Writes carry a reason (3-500 characters, trimmed) and a client request id (8-200); the
id binds the actor, scope, action, intent, reason and, for resolve, the conflict set the caller saw. An exact retry
returns the stored result; another request under the same id is 409 REQUEST_ID_REUSED. Refusals, an unresolved
evaluation included, write nothing.

Lock order: the intent's job rows (ID order), the intent row, the case row, then the identity key: the order every
submission path uses. If a job appears for the intent after its jobs were locked, the transaction starts over rather
than lock a job after the intent. No path here takes the dispatch control lock: nothing here authorizes a POST.
"""

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from harbor import retry_policy as policy
from harbor.db import connect
from harbor.erp import verify_receipt
from harbor.identity import lock_identity
from harbor.states import transition
from harbor.submit_worker import IN_FLIGHT, set_aside_filter, utc_now

log = logging.getLogger("harbor.conflict_resolution")

KIND = "conflict_verify"
MAX_LOOKUPS = policy.MAX_LOOKUPS          # per verification episode (Q6)
MAX_RESTARTS = 5
EXHAUSTED = "VERIFICATION_BUDGET_EXHAUSTED"
KNOWN_CODES = frozenset({"CREATED_AND_REJECTED", "ORDER_IDS_DIFFER", "RECEIPTS_DISAGREE"})
CONFIRMABLE_CASE = ("submission_hold", "submitting", "outcome_unknown")

Hook = Callable[[str], None]


def _noop(_: str) -> None:
    pass


class ConflictResolutionRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


class _Restart(Exception):
    """A job appeared for the intent after its jobs were locked: start the transaction over."""


# --- reading ----------------------------------------------------------------------------------------------------------

def identity_of(intent: dict) -> tuple[str, int, str, str]:
    """The intent's PO identity within its dataset epoch (RC1-774): scope, epoch, customer, PO. Conflicts, episodes,
    resolutions and other intents count only in the same epoch."""
    return intent["scope"], intent["dataset_epoch"], intent["customer_id"], intent["po_normalized"]


def lock_key(intent: dict) -> tuple[str, str, str]:
    """The identity's advisory lock, which is shared by every epoch: (scope, customer, PO)."""
    return intent["scope"], intent["customer_id"], intent["po_normalized"]


def open_conflicts(conn: psycopg.Connection, ident: tuple[str, int, str, str]) -> list[dict]:
    """Conflicts on the PO identity that no resolution has closed. Reliable under the identity lock."""
    return conn.execute(
        "SELECT c.id, c.intent_id, c.codes, c.trigger_ref, c.intent_status, c.created_at FROM submission_conflicts c "
        "WHERE c.id IN (SELECT id FROM open_submission_conflicts(%s, %s, %s, %s)) ORDER BY c.id", ident).fetchall()


def _answers(conn: psycopg.Connection, intent_id: str) -> tuple[list[dict], list[dict]]:
    """The created and rejected answers about one intent that no resolution set aside."""
    outcomes = conn.execute(
        "SELECT o.attempt_id, o.classification, o.verified, o.order_id FROM submission_attempt_outcomes o "
        "JOIN submission_attempts a ON a.id = o.attempt_id WHERE a.intent_id = %s "
        f"AND o.classification IN ('CREATED', 'REJECTED') AND {set_aside_filter('o', 'attempt_id')} "
        "ORDER BY o.attempt_id", (intent_id,)).fetchall()
    found = conn.execute(
        "SELECT o.lookup_id, o.verified, o.order_id, o.response, l.authorized_at FROM submission_lookup_outcomes o "
        "JOIN submission_lookups l ON l.id = o.lookup_id WHERE l.intent_id = %s AND o.classification = 'FOUND' "
        f"AND {set_aside_filter('o', 'lookup_id')} ORDER BY o.lookup_id", (intent_id,)).fetchall()
    return outcomes, found


def contradicts(conn: psycopg.Connection, intent_id: str, lookup_id: int) -> bool:
    """Does this lookup's answer add a contradiction? A receipt that does not verify, or a verified receipt of an
    order that no standing verified answer named. A verified receipt of an order already verified corroborates it
    (even where verified answers already disagree: that contradiction is on record, and this adds nothing new); a
    lookup that finds nothing adds nothing."""
    row = conn.execute("SELECT classification, verified, order_id FROM submission_lookup_outcomes "
                       "WHERE lookup_id = %s", (lookup_id,)).fetchone()
    if row is None or row["classification"] != "FOUND":
        return False
    if not row["verified"]:
        return True
    others = _verified_orders(conn, intent_id, exclude_lookup=lookup_id)
    return bool(others) and row["order_id"] not in others


def _verified_orders(conn: psycopg.Connection, intent_id: str, exclude_lookup: int | None = None) -> set[str]:
    outcomes, found = _answers(conn, intent_id)
    orders = {o["order_id"] for o in outcomes if o["classification"] == "CREATED" and o["verified"]}
    return orders | {f["order_id"] for f in found if f["verified"] and f["lookup_id"] != exclude_lookup}


@dataclass
class Evaluation:
    outcome: str                                   # created | unresolved
    codes: list[str] = field(default_factory=list)   # why it is unresolved: stable, value-free
    conflicts: list[int] = field(default_factory=list)
    order_id: str | None = None
    proof_lookup_id: int | None = None
    edge: str | None = None                        # confirm | adjudicate
    intent_from: str | None = None
    case_from: str | None = None
    case_to: str | None = None
    roles: list[tuple[str, int, str]] = field(default_factory=list)   # (attempt|lookup, id, role)

    def to_json(self) -> dict:
        return {"outcome": self.outcome, "codes": self.codes, "conflict_ids": self.conflicts,
                "order_id": self.order_id, "proof_lookup_id": self.proof_lookup_id, "edge": self.edge,
                "case_to": self.case_to}


def evaluate(conn: psycopg.Connection, intent: dict, conflicts: list[dict], now) -> Evaluation:
    """What the evidence proves about the open conflicts of the intent's PO. Call holding the intent, case and
    identity locks to rely on it."""
    ev = Evaluation("unresolved", conflicts=[c["id"] for c in conflicts], intent_from=intent["status"])
    codes = set()
    x = str(intent["id"])
    if any(str(c["intent_id"]) != x for c in conflicts):
        codes.add("CONFLICT_ON_OTHER_INTENT")
    if any(code not in KNOWN_CODES for c in conflicts for code in c["codes"]):
        codes.add("UNKNOWN_CONFLICT_CODE")
    others = conn.execute(
        "SELECT i.id, i.status, "
        "  EXISTS (SELECT 1 FROM submission_attempts a JOIN submission_attempt_outcomes o ON o.attempt_id = a.id "
        "          WHERE a.intent_id = i.id AND o.classification = 'CREATED') "
        "  OR EXISTS (SELECT 1 FROM submission_lookups l JOIN submission_lookup_outcomes o ON o.lookup_id = l.id "
        "             WHERE l.intent_id = i.id AND o.classification = 'FOUND') AS claims_order "
        "FROM submission_intents i WHERE i.scope = %s AND i.dataset_epoch = %s AND i.customer_id = %s "
        "AND i.po_normalized = %s AND i.id <> %s",
        (*identity_of(intent), x)).fetchall()
    if any(o["status"] != "rejected_no_create" for o in others):
        codes.add("REPLACEMENT_RECONCILIATION_REQUIRED")
    if any(o["claims_order"] for o in others):
        codes.add("COMPETING_CREATED_CLAIM")

    case = conn.execute("SELECT status FROM cases WHERE id = %s", (intent["case_id"],)).fetchone()["status"]
    latest = conn.execute("SELECT id FROM submission_intents WHERE case_id = %s ORDER BY created_at DESC LIMIT 1",
                          (intent["case_id"],)).fetchone()["id"]
    ev.case_from = case
    if str(latest) != x:
        codes.add("NOT_LATEST_INTENT")
    if intent["status"] == "rejected_no_create":
        codes.add("REJECTED_TARGET_NOT_SUPPORTED")    # reopened or not: ADR 0022 stays as it is
    elif intent["status"] in IN_FLIGHT and case in CONFIRMABLE_CASE:
        ev.edge, ev.case_to = "confirm", "submitted"
    elif intent["status"] == "confirmed" and case == "submitted":
        ev.edge, ev.case_to = "adjudicate", case
    else:
        codes.add("TARGET_STATE_UNSUPPORTED")
    if conn.execute("SELECT 1 FROM jobs WHERE intent_id = %s AND kind = 'submit' AND state = 'running' "
                    "AND lease_until > %s", (x, now)).fetchone():
        codes.add("SEND_IN_FLIGHT")

    outcomes, found = _answers(conn, x)
    if len(_verified_orders(conn, x)) > 1:
        codes.add("VERIFIED_ORDER_IDS_DIFFER")    # the destination's one-order-per-reference guarantee is contradicted
    newest = max((c["created_at"] for c in conflicts), default=None)
    fresh = [f for f in found if f["verified"] and newest is not None and f["authorized_at"] > newest]
    proof = fresh[-1] if fresh else None
    if proof is None:
        codes.add("NO_FRESH_PROOF")
    elif not verify_receipt(intent["command"], proof["response"], expected_sha256=intent["command_sha256"].strip(),
                            expected_dataset=intent["dataset"]).ok:
        codes.add("PROOF_FAILS_VERIFICATION")    # re-checked from the stored answer, not trusted from the flag
        proof = None
    if proof is not None:
        order = proof["order_id"]
        ev.order_id, ev.proof_lookup_id = order, proof["lookup_id"]
        for o in outcomes:
            if o["classification"] == "REJECTED" or not o["verified"]:
                ev.roles.append(("attempt", o["attempt_id"], "set_aside"))
            elif o["order_id"] == order:
                ev.roles.append(("attempt", o["attempt_id"], "corroborates"))
            else:
                codes.add("VERIFIED_ORDER_IDS_DIFFER")
        for f in found:
            if f["lookup_id"] == proof["lookup_id"]:
                ev.roles.append(("lookup", f["lookup_id"], "proof"))
            elif not f["verified"]:
                ev.roles.append(("lookup", f["lookup_id"], "set_aside"))
            elif f["order_id"] == order:
                ev.roles.append(("lookup", f["lookup_id"], "corroborates"))
            else:
                codes.add("VERIFIED_ORDER_IDS_DIFFER")
        if intent["status"] == "confirmed":
            confirmed = conn.execute(
                "SELECT coalesce((SELECT order_id FROM submission_attempt_outcomes WHERE attempt_id = %s), "
                "(SELECT order_id FROM submission_lookup_outcomes WHERE lookup_id = %s)) AS o",
                (intent["confirmed_attempt_id"], intent["confirmed_lookup_id"])).fetchone()["o"]
            if confirmed != order:
                codes.add("VERIFIED_ORDER_IDS_DIFFER")
    ev.codes = sorted(codes)
    if not codes:
        ev.outcome = "created"
    return ev


# --- episodes ---------------------------------------------------------------------------------------------------------

def _episodes(conn: psycopg.Connection, ident: tuple[str, int, str, str]) -> list[dict]:
    return conn.execute("SELECT * FROM conflict_verify_episodes WHERE scope = %s AND dataset_epoch = %s "
                        "AND customer_id = %s AND po_normalized = %s ORDER BY seq", ident).fetchall()


def current_episode(conn: psycopg.Connection, ident: tuple[str, int, str, str]) -> dict | None:
    """The identity's latest episode, unless a resolution closed it."""
    eps = _episodes(conn, ident)
    if not eps:
        return None
    last = eps[-1]
    closed = conn.execute("SELECT 1 FROM submission_conflict_resolutions WHERE episode_id = %s",
                          (last["id"],)).fetchone()
    return None if closed else last


def episode_view(conn: psycopg.Connection, ep: dict, now) -> dict:
    job = conn.execute("SELECT id, state, hold_reason, not_before, window_started_at FROM jobs "
                       "WHERE episode_id = %s", (ep["id"],)).fetchone()
    used = conn.execute("SELECT count(*) AS n FROM submission_lookups WHERE job_id = %s", (job["id"],)).fetchone()["n"]
    start = job["window_started_at"]
    over = start is not None and policy.window_over(now, start)
    return {"episode_id": ep["id"], "seq": ep["seq"], "intent_id": str(ep["intent_id"]),
            "opened_reason": ep["opened_reason"], "opened_by": ep["actor"], "job_id": job["id"],
            "job_state": job["state"], "hold_reason": job["hold_reason"],
            "not_before": None if job["not_before"] is None else job["not_before"].isoformat(),
            "lookups_used": used, "max_lookups": MAX_LOOKUPS,
            "window_started_at": None if start is None else start.isoformat(),
            "window_ends_at": None if start is None else policy.deadline(start).isoformat(),
            "window_over": over, "renewable": over}


# --- requests ---------------------------------------------------------------------------------------------------------

def fingerprint(*, actor: str, scope: str, action: str, intent_id: str, reason: str,
                conflict_ids: list[int] | None) -> str:
    body = [actor, scope, action, str(intent_id), reason.strip(),
            None if conflict_ids is None else sorted(set(conflict_ids))]
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()


def _check(reason: str, client_request_id: str) -> None:
    if not isinstance(client_request_id, str) or not 8 <= len(client_request_id) <= 200:
        raise ConflictResolutionRefused(422, "INVALID_REQUEST", "client_request_id must be 8-200 characters.")
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        raise ConflictResolutionRefused(422, "REASON_REQUIRED", "Say why (3-500 characters).")


def _replay(conn: psycopg.Connection, actor: str, client_request_id: str, fp: str) -> tuple[int, dict] | None:
    prior = conn.execute("SELECT fingerprint, result FROM conflict_requests WHERE actor = %s "
                         "AND client_request_id = %s", (actor, client_request_id)).fetchone()
    if prior is None:
        return None
    if prior["fingerprint"].strip() != fp:
        raise ConflictResolutionRefused(409, "REQUEST_ID_REUSED",
                                        "This request id was already used for another request.")
    return 200, {**prior["result"], "replayed": True}


def _scoped_intent(conn: psycopg.Connection, intent_id: str, scope: str) -> dict:
    row = conn.execute("SELECT * FROM submission_intents WHERE id = %s AND scope = %s", (intent_id, scope)).fetchone()
    if row is None:
        raise ConflictResolutionRefused(404, "NOT_FOUND", "No such submission.")
    return row


def _lock(conn: psycopg.Connection, intent_id: str) -> tuple[dict, str]:
    """The intent's jobs (ID order), the intent, its case, its identity. Returns the intent and the case status."""
    ids = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE intent_id = %s ORDER BY id",
                                         (intent_id,)).fetchall()]
    conn.execute("SELECT id FROM jobs WHERE id = ANY(%s) ORDER BY id FOR UPDATE", (ids,))
    intent = conn.execute("SELECT * FROM submission_intents WHERE id = %s FOR UPDATE", (intent_id,)).fetchone()
    case = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE",
                        (intent["case_id"],)).fetchone()["status"]
    lock_identity(conn, *lock_key(intent))
    again = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE intent_id = %s ORDER BY id",
                                           (intent_id,)).fetchall()]
    if again != ids:
        raise _Restart()
    return intent, case


def _write(database_url: str, *, action: str, intent_id: str, scope: str, actor: str, reason: str,
           client_request_id: str, conflict_ids: list[int] | None, request_id: str | None,
           body: Callable[[psycopg.Connection, dict], tuple[int, dict]]) -> tuple[int, dict]:
    _check(reason, client_request_id)
    fp = fingerprint(actor=actor, scope=scope, action=action, intent_id=intent_id, reason=reason,
                     conflict_ids=conflict_ids)
    for _ in range(MAX_RESTARTS):
        try:
            with connect(database_url) as conn, conn.transaction():
                _scoped_intent(conn, intent_id, scope)
                replay = _replay(conn, actor, client_request_id, fp)
                if replay is not None:
                    return replay
                intent, _ = _lock(conn, intent_id)
                replay = _replay(conn, actor, client_request_id, fp)   # a twin committed while we waited
                if replay is not None:
                    return replay
                status, result = body(conn, intent)
                result = {**result, "replayed": False}
                conn.execute("INSERT INTO conflict_requests (actor, client_request_id, action, fingerprint, scope, "
                             "intent_id, status, result, request_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                             (actor, client_request_id, action, fp, scope, intent_id, status, Jsonb(result),
                              request_id))
                return status, result
        except _Restart:
            continue
        except psycopg.errors.UniqueViolation as err:
            if err.diag.constraint_name != "conflict_requests_pkey":
                raise
            with connect(database_url) as conn:   # the same id was used concurrently: its result decides
                replay = _replay(conn, actor, client_request_id, fp)
            if replay is not None:
                return replay
            raise
    raise ConflictResolutionRefused(409, "CONCURRENT_CHANGE", "The submission kept changing; try again.")


def _need_open(conn: psycopg.Connection, intent: dict) -> list[dict]:
    conflicts = open_conflicts(conn, identity_of(intent))
    if not conflicts:
        raise ConflictResolutionRefused(409, "NO_OPEN_CONFLICT", "No submission conflict is open on this PO.")
    return conflicts


def _open_episode(conn: psycopg.Connection, intent: dict, *, actor: str, reason: str, request_id: str | None,
                  opened_reason: str, previous: dict | None) -> dict:
    ep = conn.execute(
        "INSERT INTO conflict_verify_episodes (scope, dataset_epoch, customer_id, po_normalized, seq, previous_id, "
        "previous_seq, intent_id, case_id, opened_reason, actor, reason, request_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
        (*identity_of(intent), 1 if previous is None else previous["seq"] + 1,
         None if previous is None else previous["id"], None if previous is None else previous["seq"],
         intent["id"], intent["case_id"], opened_reason, actor, reason.strip(), request_id)).fetchone()
    conn.execute("INSERT INTO jobs (case_id, kind, intent_id, episode_id, requested_by) VALUES (%s, %s, %s, %s, %s)",
                 (intent["case_id"], KIND, intent["id"], ep["id"], actor))
    return ep


def verify(database_url: str, intent_id: str, *, scope: str, actor: str, reason: str, client_request_id: str,
           request_id: str | None = None, clock=utc_now) -> tuple[int, dict]:
    """Ask for fresh evidence: open a verification episode for the PO (201), or join the one already open (200).
    Lookup-only: nothing here or in its job authorizes a POST."""

    def body(conn, intent):
        _need_open(conn, intent)
        ident = identity_of(intent)
        cur = current_episode(conn, ident)
        if cur is not None:
            if str(cur["intent_id"]) != str(intent["id"]):
                raise ConflictResolutionRefused(409, "VERIFICATION_ACTIVE_FOR_ANOTHER_INTENT",
                                                "A verification of another submission of this PO is open.",
                                                {"episode_id": cur["id"]})
            view = episode_view(conn, cur, clock())
            outcome = "exhausted" if view["job_state"] == "exhausted" else "joined"
            return 200, {"outcome": outcome, "verification": view}
        eps = _episodes(conn, ident)
        ep = _open_episode(conn, intent, actor=actor, reason=reason, request_id=request_id, opened_reason="new",
                           previous=eps[-1] if eps else None)
        log.warning("conflict verification opened: intent %s episode %s by %s", intent["id"], ep["id"], actor)
        return 201, {"outcome": "opened", "verification": episode_view(conn, ep, clock())}

    return _write(database_url, action="verify", intent_id=intent_id, scope=scope, actor=actor, reason=reason,
                  client_request_id=client_request_id, conflict_ids=None, request_id=request_id, body=body)


def renew(database_url: str, intent_id: str, *, scope: str, actor: str, reason: str, client_request_id: str,
          request_id: str | None = None, clock=utc_now) -> tuple[int, dict]:
    """Open a new verification budget, explicitly, only after the current episode's window has closed. Never
    automatic; the old episode's lookups stay counted against it."""

    def body(conn, intent):
        _need_open(conn, intent)
        ident = identity_of(intent)
        cur = current_episode(conn, ident)
        if cur is None:
            raise ConflictResolutionRefused(409, "NO_VERIFICATION", "No verification is open to renew.")
        if str(cur["intent_id"]) != str(intent["id"]):
            raise ConflictResolutionRefused(409, "VERIFICATION_ACTIVE_FOR_ANOTHER_INTENT",
                                            "A verification of another submission of this PO is open.",
                                            {"episode_id": cur["id"]})
        now = clock()
        view = episode_view(conn, cur, now)
        if not view["window_over"]:
            raise ConflictResolutionRefused(409, "BUDGET_NOT_EXHAUSTED",
                                            "The current verification window has not closed.",
                                            {"window_ends_at": view["window_ends_at"]})
        if view["job_state"] not in ("done", "exhausted"):
            conn.execute("UPDATE jobs SET state = 'exhausted', hold_reason = %s, lease_until = NULL, "
                         "not_before = NULL, updated_at = now() WHERE id = %s", (EXHAUSTED, view["job_id"]))
        ep = _open_episode(conn, intent, actor=actor, reason=reason, request_id=request_id, opened_reason="renewal",
                           previous=cur)
        log.warning("conflict verification renewed: intent %s episode %s by %s", intent["id"], ep["id"], actor)
        return 201, {"outcome": "renewed", "previous_episode_id": cur["id"],
                     "verification": episode_view(conn, ep, now)}

    return _write(database_url, action="renew", intent_id=intent_id, scope=scope, actor=actor, reason=reason,
                  client_request_id=client_request_id, conflict_ids=None, request_id=request_id, body=body)


def _resolution_json(conn: psycopg.Connection, resolution_id: int) -> dict:
    r = conn.execute("SELECT * FROM submission_conflict_resolutions WHERE id = %s", (resolution_id,)).fetchone()
    items = [x["conflict_id"] for x in conn.execute(
        "SELECT conflict_id FROM submission_conflict_resolution_items WHERE resolution_id = %s ORDER BY conflict_id",
        (resolution_id,)).fetchall()]
    evidence = [{"kind": "attempt" if e["attempt_id"] is not None else "lookup",
                 "id": e["attempt_id"] if e["attempt_id"] is not None else e["lookup_id"], "role": e["role"]}
                for e in conn.execute("SELECT * FROM submission_resolution_evidence WHERE resolution_id = %s "
                                      "ORDER BY id", (resolution_id,)).fetchall()]
    return {"id": r["id"], "intent_id": str(r["intent_id"]), "case_id": str(r["case_id"]), "outcome": r["outcome"],
            "order_id": r["order_id"], "proof_lookup_id": r["proof_lookup_id"], "edge": r["edge"],
            "episode_id": r["episode_id"], "intent_from": r["intent_from"], "case_from": r["case_from"],
            "case_to": r["case_to"], "actor": r["actor"], "reason": r["reason"], "conflict_ids": items,
            "evidence": evidence, "created_at": r["created_at"].isoformat()}


def resolve(database_url: str, intent_id: str, *, scope: str, actor: str, reason: str, client_request_id: str,
            conflict_ids: list[int], request_id: str | None = None, hook: Hook = _noop,
            clock=utc_now) -> tuple[int, dict]:
    """Record a created resolution of the PO's open conflicts, if the evidence proves it (201). The caller names the
    conflict set it reviewed: if that set has changed, 409 EVIDENCE_CHANGED. If a committed resolution already closed
    exactly those conflicts, 200 with it. If the evidence does not prove creation, 409 UNRESOLVED with the codes."""
    if not isinstance(conflict_ids, list) or not conflict_ids or not all(isinstance(i, int) for i in conflict_ids):
        raise ConflictResolutionRefused(422, "INVALID_REQUEST", "Name the open conflict ids you reviewed.")
    expected = sorted(set(conflict_ids))

    def body(conn, intent):
        ident = identity_of(intent)
        conflicts = open_conflicts(conn, ident)
        have = [c["id"] for c in conflicts]
        if have != expected:
            done = conn.execute(
                "SELECT DISTINCT resolution_id FROM submission_conflict_resolution_items i "
                "JOIN submission_conflicts c ON c.id = i.conflict_id WHERE i.conflict_id = ANY(%s) "
                "AND c.scope = %s AND c.dataset_epoch = %s AND c.customer_id = %s AND c.po_normalized = %s",
                (expected, *ident)).fetchall()
            covered = conn.execute(
                "SELECT count(*) AS n FROM submission_conflict_resolution_items WHERE conflict_id = ANY(%s)",
                (expected,)).fetchone()["n"]
            if len(done) == 1 and covered == len(expected):
                return 200, {"outcome": "already_resolved", "resolution": _resolution_json(conn, done[0][
                    "resolution_id"]), "open_conflict_ids": have}
            raise ConflictResolutionRefused(409, "EVIDENCE_CHANGED", "The open conflicts are not the ones you "
                                            "reviewed; review them again.", {"open_conflict_ids": have})
        ev = evaluate(conn, intent, conflicts, clock())
        hook("evaluated")    # test seam: holding job, intent, case and identity locks
        if ev.outcome != "created":
            raise ConflictResolutionRefused(409, "UNRESOLVED", "The evidence does not prove what happened; the "
                                            "conflict stays open.", {"codes": ev.codes, "conflict_ids": have})
        ep = current_episode(conn, ident)
        rid = conn.execute(
            "INSERT INTO submission_conflict_resolutions (scope, dataset_epoch, customer_id, po_normalized, intent_id, "
            "case_id, episode_id, outcome, proof_lookup_id, order_id, edge, intent_from, case_from, case_to, actor, "
            "reason, client_request_id, request_id) VALUES (%s, %s, %s, %s, %s, %s, %s, 'created', %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s) RETURNING id",
            (*ident, intent["id"], intent["case_id"], None if ep is None else ep["id"], ev.proof_lookup_id,
             ev.order_id, ev.edge, ev.intent_from, ev.case_from, ev.case_to, actor, reason.strip(),
             client_request_id, request_id)).fetchone()["id"]
        for cid in have:
            conn.execute("INSERT INTO submission_conflict_resolution_items (resolution_id, intent_id, conflict_id) "
                         "VALUES (%s, %s, %s)", (rid, intent["id"], cid))
        for kind, eid, role in ev.roles:
            conn.execute("INSERT INTO submission_resolution_evidence (resolution_id, intent_id, attempt_id, "
                         "lookup_id, role) VALUES (%s, %s, %s, %s, %s)",
                         (rid, intent["id"], eid if kind == "attempt" else None, eid if kind == "lookup" else None,
                          role))
        if ev.edge == "confirm":
            conn.execute("UPDATE submission_intents SET status = 'confirmed', confirmed_lookup_id = %s, "
                         "updated_at = now() WHERE id = %s", (ev.proof_lookup_id, intent["id"]))
            transition(conn, intent["case_id"], "submitted", actor=actor,
                       reason="submission conflict resolved from evidence",
                       ref={"resolution_id": rid, "intent_id": str(intent["id"]), "order_id": ev.order_id,
                            "confirmed_by": f"lookup:{ev.proof_lookup_id}", "conflict_ids": have},
                       expect_from=(ev.case_from,))
            conn.execute("UPDATE jobs SET state = 'done', hold_reason = NULL, lease_until = NULL, not_before = NULL, "
                         "updated_at = now() WHERE intent_id = %s AND kind = 'submit' AND state <> 'done'",
                         (intent["id"],))
        conn.execute("UPDATE jobs SET state = 'done', hold_reason = 'CONFLICTS_CLOSED', lease_until = NULL, "
                     "not_before = NULL, updated_at = now() WHERE intent_id = %s AND kind = %s "
                     "AND state NOT IN ('done', 'exhausted')", (intent["id"], KIND))
        hook("resolved")     # still inside the transaction: a kill here leaves nothing
        log.warning("submission conflict resolved: intent %s resolution %s (%s) by %s: conflicts %s",
                    intent["id"], rid, ev.edge, actor, ",".join(map(str, have)))
        case = conn.execute("SELECT status FROM cases WHERE id = %s", (intent["case_id"],)).fetchone()["status"]
        status = conn.execute("SELECT status FROM submission_intents WHERE id = %s",
                              (intent["id"],)).fetchone()["status"]
        return 201, {"outcome": "created", "resolution": _resolution_json(conn, rid), "intent_status": status,
                     "case_status": case}

    return _write(database_url, action="resolve", intent_id=intent_id, scope=scope, actor=actor, reason=reason,
                  client_request_id=client_request_id, conflict_ids=expected, request_id=request_id, body=body)


def state(database_url: str, intent_id: str, *, scope: str, clock=utc_now) -> dict:
    """What a person needs to decide: the open and resolved conflicts of the PO, the verification budget, and what
    the evidence proves right now. Read without locks: advisory; resolve re-checks everything under its locks."""
    with connect(database_url) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        intent = _scoped_intent(conn, intent_id, scope)
        ident = identity_of(intent)
        now = clock()
        conflicts = open_conflicts(conn, ident)
        case = conn.execute("SELECT status FROM cases WHERE id = %s", (intent["case_id"],)).fetchone()["status"]
        resolved = conn.execute(
            "SELECT i.conflict_id, i.resolution_id FROM submission_conflict_resolution_items i "
            "JOIN submission_conflicts c ON c.id = i.conflict_id WHERE c.scope = %s AND c.dataset_epoch = %s "
            "AND c.customer_id = %s AND c.po_normalized = %s ORDER BY i.conflict_id", ident).fetchall()
        resolutions = [_resolution_json(conn, r["id"]) for r in conn.execute(
            "SELECT id FROM submission_conflict_resolutions WHERE scope = %s AND dataset_epoch = %s "
            "AND customer_id = %s AND po_normalized = %s ORDER BY id", ident).fetchall()]
        ep = current_episode(conn, ident)
        latest = _episodes(conn, ident)
        return {
            "intent_id": str(intent["id"]), "case_id": str(intent["case_id"]), "intent_status": intent["status"],
            "case_status": case,
            "open_conflicts": [{"id": c["id"], "intent_id": str(c["intent_id"]), "codes": c["codes"],
                                "trigger": c["trigger_ref"], "intent_status": c["intent_status"],
                                "created_at": c["created_at"].isoformat()} for c in conflicts],
            "resolved_conflicts": [{"id": r["conflict_id"], "resolution_id": r["resolution_id"]} for r in resolved],
            "resolutions": resolutions,
            "verification": None if ep is None else episode_view(conn, ep, now),
            "episodes": len(latest),
            "evaluation": evaluate(conn, intent, conflicts, now).to_json() if conflicts else None,
        }
