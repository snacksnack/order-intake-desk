"""The submission worker (PRD SU-01..09; RC1-748 ADR 0020, RC1-749 ADR 0021).

Each claim of a `submit` job does at most one lookup and at most one POST:

1. **Begin**, one transaction (fence the claim, lock the intent):
   - intent `pending`: authorize the first dispatch (attempt row committed before any byte is sent);
   - intent past pending: decide from the evidence already persisted (create answers and lookups, whoever recorded
     them), before any budget or deadline is consulted; if nothing decides it, look the order up by external reference
     when any attempt might have created it, otherwise (every attempt proven not created) authorize the next POST with
     the same key and stored bytes.
2. **Lookup**: authorized in begin's transaction (a row naming its budget window, committed before the request, so a
   crash after the request still consumed the budget), sent outside any transaction, then its answer is appended and
   the claim decides again. A lookup that does not find the order proves nothing: the next step is the same key and
   stored bytes, never a new key.
3. **Dispatch** (outside any transaction): the stored command's canonical bytes under the stored key.
4. **Outcome**, one transaction: record the answer, decide from all evidence, or schedule the next claim under the
   retry policy (harbor.retry_policy), or exhaust the budget into a submission hold.

**Evidence, not ownership, decides.** Every evidence row (attempt outcome or lookup) is inserted holding the intent row
FOR UPDATE, whether or not the writer still owns the claim (`applied` records only that). Decisions read all of it
under the same lock, so evidence cannot slip in between a check and a decision. A confirmation names a verified
receipt of this intent's command hash and dataset; a no-create rejection names its own REJECTED answer; the database
refuses either without that reference (migration 0011). Contradictory evidence holds the case
(`RECEIPT_CONFLICT`), or, if it arrives after the intent is terminal, is recorded as a conflict that blocks a new
approval of the same PO, while the intent keeps its receipt and its uniqueness reservation.

**A verified no-create rejection reopens review** (RC1-767, ADR 0022). In the transaction that records it, the
approval is invalidated (`approval_invalidations`, append-only) and, unless a submission conflict is open on the PO
identity, the case moves `submission_rejected -> draft_ready` with a `case_reopenings` record. With a conflict open the
case stays `submission_rejected` until RC1-750 resolves it. A conflict on the identity also stops any further dispatch
for it (`SUBMISSION_CONFLICT` hold before the POST), so an approval that committed before the conflict cannot send.

**A pause withholds authorization, not evidence** (RC1-772, ADR 0030). The pause check runs in the transaction that
would insert the attempt row, after every other pre-dispatch hold. Paused: no attempt row is written. With no uncertain
send the job is parked until dispatch resumes; with an uncertain send it is scheduled for a lookup-only claim (same
budgets, same window, backoff between lookups), so reconciliation and decisions from evidence carry on.

**A restore asks the destination first** (RC1-784, ADR 0035). An intent a restore listed as in flight counts as
uncertain until a lookup made after the restore is answered, so even a `pending` one is looked up before any POST. A
verified FOUND confirms it (`pending -> confirmed`, guarded in migration 0021); anything else proves nothing and is
followed by the same key and stored bytes.

No model is on this path (tests/test_boundary.py). Lock order everywhere: job row, then intent row, then case row, then
the identity key (advisory), then the scope's dispatch control lock (advisory, shared; authorization only). The
late-evidence path holds no job row: intent row, then case row, then identity.
"""

import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from harbor import datasets, dispatch_control
from harbor import retry_policy as policy
from harbor.erp import (
    CreateOutcome,
    ErpAdapter,
    LookupOutcome,
    ReceiptCheck,
    canonical_bytes,
    rejection_code,
    verify_receipt,
)
from harbor.hashing import sha256_bytes
from harbor.identity import lock_identity
from harbor.states import transition
from harbor.submission_jobs import LEASE_SECONDS, StaleClaim, SubmitClaim, claim, fence

log = logging.getLogger("harbor.submit_worker")

SERVICE_ACTOR = "service:submit"
MAX_CLAIMS = policy.MAX_CLAIMS_BEFORE_DISPATCH
CREATE_TIMEOUT_SECONDS = 10.0  # one bounded call; a timeout is UNKNOWN, never a failure
TERMINAL = ("confirmed", "rejected_no_create")
IN_FLIGHT = ("dispatching", "outcome_unknown")
OPEN_CASE = ("approved", "submitting", "outcome_unknown")

Hook = Callable[[str], None]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Env:
    """The clock and the jitter draw; tests replace them, production uses these."""
    clock: Callable[[], datetime] = utc_now
    draw: Callable[[], float] = random.random


DEFAULT_ENV = Env()


@dataclass(frozen=True)
class Attempt:
    id: int
    number: int
    body: bytes
    key: str


@dataclass(frozen=True)
class LookupAuth:
    """Begin's answer when the order must be looked up before any POST: the committed authorization row."""
    id: int


@dataclass
class Result:
    """How one claim ended, for logs and tests. Identifiers, classifications and codes only."""
    action: str   # submitted | rejected | held | retry_scheduled | exhausted | stale
    detail: dict = field(default_factory=dict)


def _noop(_: str) -> None:
    pass


# --- persistence helpers ---------------------------------------------------------------------------------------------

def _lock_intent(conn: psycopg.Connection, intent_id: str) -> dict:
    return conn.execute("SELECT * FROM submission_intents WHERE id = %s FOR UPDATE", (intent_id,)).fetchone()


def _set_intent(conn: psycopg.Connection, intent_id: str, status: str, proof: dict | None = None, *,
                confirmed_attempt_id: int | None = None, confirmed_lookup_id: int | None = None,
                rejected_attempt_id: int | None = None) -> None:
    conn.execute("UPDATE submission_intents SET status = %s, no_create_proof = COALESCE(%s, no_create_proof), "
                 "confirmed_attempt_id = COALESCE(%s, confirmed_attempt_id), "
                 "confirmed_lookup_id = COALESCE(%s, confirmed_lookup_id), "
                 "rejected_attempt_id = COALESCE(%s, rejected_attempt_id), updated_at = now() WHERE id = %s",
                 (status, Jsonb(proof) if proof else None, confirmed_attempt_id, confirmed_lookup_id,
                  rejected_attempt_id, intent_id))


def _set_job(conn: psycopg.Connection, job_id: int, state: str, reason: str | None, *,
             not_before: datetime | None = None, remote_not_before: datetime | None = None,
             remote_wait_unresolved: bool = False) -> None:
    """The destination's wait only ever grows: a later, shorter Retry-After never shortens an earlier deadline, and an
    unresolved wait stays unresolved."""
    conn.execute("UPDATE jobs SET state = %s, hold_reason = %s, lease_until = NULL, not_before = %s, "
                 "remote_not_before = GREATEST(remote_not_before, %s), "
                 "remote_wait_unresolved = remote_wait_unresolved OR %s, updated_at = now() WHERE id = %s",
                 (state, reason, not_before, remote_not_before, remote_wait_unresolved, job_id))


def _case_status(conn: psycopg.Connection, case_id: str) -> str:
    return conn.execute("SELECT status FROM cases WHERE id = %s", (case_id,)).fetchone()["status"]


def _lock_case_and_identity(conn: psycopg.Connection, intent: dict) -> str:
    """The case row (FOR NO KEY UPDATE), then the intent's identity key: the tail of the lock order. Returns the
    case status."""
    status = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE",
                          (intent["case_id"],)).fetchone()["status"]
    lock_identity(conn, intent["scope"], intent["customer_id"], intent["po_normalized"])
    return status


def open_conflicts(conn: psycopg.Connection, intent: dict) -> list[int]:
    """Conflict ids recorded on the intent's PO identity. Read holding the identity lock to rely on the answer."""
    return [r["id"] for r in conn.execute(
        "SELECT id FROM submission_conflicts WHERE scope = %s AND dataset_epoch = %s AND customer_id = %s "
        "AND po_normalized = %s ORDER BY id",
        (intent["scope"], intent["dataset_epoch"], intent["customer_id"], intent["po_normalized"])).fetchall()]


def _outcome_row(outcome: CreateOutcome, check: ReceiptCheck, checked_sha256: str, checked_dataset: str) -> dict:
    """The protected evidence: the full response (or its raw text) and the full receipt problems, values included."""
    body = outcome.body if isinstance(outcome.body, dict) else None
    order_id = body["order_id"] if outcome.kind == "CREATED" else None   # classify validated its shape
    return {"classification": outcome.kind, "http_status": outcome.status, "replayed": outcome.replayed,
            "retry_after": outcome.retry_after, "detail": outcome.detail, "response": body,
            "response_raw": outcome.raw, "receipt_problems": check.problems,
            "verified": outcome.kind == "CREATED" and check.ok, "order_id": order_id,
            "checked_sha256": checked_sha256, "checked_dataset": checked_dataset,
            "retry_after_problem": outcome.retry_problem, "retry_until": outcome.retry_until}


_COMPARED = ("classification", "http_status", "replayed", "detail", "response", "response_raw", "receipt_problems",
             "verified", "order_id")


def record_outcome(conn: psycopg.Connection, attempt_id: int, token: int, row: dict, *, applied: bool) -> bool:
    """Write the outcome of one attempt, inside a transaction that holds its intent row. Idempotent: writing the same
    outcome again changes nothing and returns False; a different outcome for the same attempt is refused (evidence is
    never overwritten)."""
    inserted = conn.execute(
        "INSERT INTO submission_attempt_outcomes (attempt_id, fencing_token, classification, http_status, replayed, "
        "retry_after, detail, response, response_raw, receipt_problems, verified, order_id, applied, checked_sha256, "
        "checked_dataset, retry_after_problem, retry_until) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (attempt_id) DO NOTHING RETURNING 1",
        (attempt_id, token, row["classification"], row["http_status"], row["replayed"], row["retry_after"],
         row["detail"], Jsonb(row["response"]) if row["response"] is not None else None, row["response_raw"],
         Jsonb(row["receipt_problems"]), row["verified"], row["order_id"], applied, row["checked_sha256"],
         row["checked_dataset"], row["retry_after_problem"], row["retry_until"])).fetchone()
    if inserted:
        return True
    have = conn.execute("SELECT * FROM submission_attempt_outcomes WHERE attempt_id = %s", (attempt_id,)).fetchone()
    if have["fencing_token"] != token or any(have[k] != row[k] for k in _COMPARED):
        raise RuntimeError(f"attempt {attempt_id} already has a different outcome; evidence is never overwritten")
    return False


def _authorize_lookup(conn: psycopg.Connection, c: SubmitClaim, intent: dict) -> LookupAuth:
    """Commit (with the caller's transaction) the right to make one lookup, before the request, in this window."""
    return LookupAuth(conn.execute(
        "INSERT INTO submission_lookups (intent_id, job_id, fencing_token, window_started_at, dataset, external_ref, "
        "checked_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (c.intent_id, c.job_id, c.token, c.window_started_at, intent["dataset"], intent["external_ref"],
         intent["command_sha256"].strip())).fetchone()["id"])


def _record_lookup(conn: psycopg.Connection, c: SubmitClaim, auth: LookupAuth, lk: LookupOutcome,
                   check: ReceiptCheck, *, applied: bool) -> int:
    """Append what the lookup answered, holding the intent row. At most one answer per lookup."""
    body = lk.body if isinstance(lk.body, dict) else None
    conn.execute(
        "INSERT INTO submission_lookup_outcomes (lookup_id, fencing_token, classification, http_status, detail, "
        "response, response_raw, receipt_problems, verified, order_id, applied) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (auth.id, c.token, lk.kind, lk.status, lk.detail, Jsonb(body) if body is not None else None, lk.raw,
         Jsonb(check.problems), lk.kind == "FOUND" and check.ok, body["order_id"] if lk.kind == "FOUND" else None,
         applied))
    return auth.id


# --- the budget window -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Window:
    dispatches: int
    lookups: int


def _window(conn: psycopg.Connection, c: SubmitClaim) -> Window:
    row = conn.execute(
        "SELECT (SELECT count(*) FROM submission_attempts WHERE intent_id = %s AND started_at >= %s) AS d, "
        "       (SELECT count(*) FROM submission_lookups WHERE intent_id = %s AND window_started_at = %s) AS l",
        (c.intent_id, c.window_started_at, c.intent_id, c.window_started_at)).fetchone()
    return Window(row["d"], row["l"])


def restore_suspect(conn: psycopg.Connection, intent_id: str) -> bool:
    """Whether a restore listed this intent as in flight (RC1-784, ADR 0035)."""
    return conn.execute("SELECT EXISTS (SELECT 1 FROM harbor_restore_suspects WHERE intent_id = %s) AS s",
                        (intent_id,)).fetchone()["s"]


def restore_unlooked(conn: psycopg.Connection, intent_id: str) -> bool:
    """A restore suspect with no answered lookup since its restore: its restored status is what Harbor knew at the
    backup, so the destination is asked before any POST (ADR 0035 section 4)."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM harbor_restore_suspects WHERE intent_id = %(i)s) "
        "AND NOT EXISTS (SELECT 1 FROM harbor_restore_suspects s JOIN harbor_restores r ON r.id = s.restore_id "
        "  JOIN submission_lookups l ON l.intent_id = s.intent_id "
        "   AND l.id > (r.id_floors ->> 'submission_lookups_id_seq')::bigint "
        "  JOIN submission_lookup_outcomes o ON o.lookup_id = l.id "
        "  WHERE s.intent_id = %(i)s AND r.id = (SELECT max(restore_id) FROM harbor_restore_suspects "
        "                                         WHERE intent_id = %(i)s)) AS u",
        {"i": intent_id}).fetchone()["u"]


def _uncertain(conn: psycopg.Connection, intent_id: str) -> bool:
    """Whether any attempt might have created an order: an UNKNOWN answer, or none recorded (lost or in flight); or
    the intent was in flight when a restore discarded its evidence and has not been looked up since."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM submission_attempts a LEFT JOIN submission_attempt_outcomes o "
        "ON o.attempt_id = a.id WHERE a.intent_id = %s AND (o.attempt_id IS NULL OR o.classification = 'UNKNOWN')) "
        "AS u", (intent_id,)).fetchone()["u"] or restore_unlooked(conn, intent_id)


NO_CREATE = ("THROTTLED", "CONFLICT", "INVALID", "REJECTED")   # classes whose answer carries a no-create guarantee


def remote_outcome(conn: psycopg.Connection, intent_id: str) -> str:
    """What is known about the destination, derived from explicit evidence only (any writer, applied or not):
    `created` if any answer or lookup saw an order; `not_dispatched` with no attempt; `not_created` only if every
    attempt has an answer whose class guarantees nothing was created; otherwise `unknown`."""
    row = conn.execute(
        "SELECT (SELECT count(*) FROM submission_attempts WHERE intent_id = %(i)s) AS attempts, "
        "  (SELECT count(*) FROM submission_attempts a JOIN submission_attempt_outcomes o ON o.attempt_id = a.id "
        "   WHERE a.intent_id = %(i)s AND o.classification = ANY(%(nc)s)) AS no_create, "
        "  EXISTS (SELECT 1 FROM submission_attempts a JOIN submission_attempt_outcomes o ON o.attempt_id = a.id "
        "          WHERE a.intent_id = %(i)s AND o.classification = 'CREATED') "
        "  OR EXISTS (SELECT 1 FROM submission_lookups l JOIN submission_lookup_outcomes o ON o.lookup_id = l.id "
        "             WHERE l.intent_id = %(i)s AND o.classification = 'FOUND') AS created",
        {"i": intent_id, "nc": list(NO_CREATE)}).fetchone()
    if row["created"]:
        return "created"
    if row["attempts"] == 0:
        return "not_dispatched"
    return "not_created" if row["no_create"] == row["attempts"] else "unknown"


# --- evidence and the verdict ----------------------------------------------------------------------------------------

@dataclass
class Verdict:
    kind: str                            # confirm | reject | mismatch | conflict | open
    codes: list[str] = field(default_factory=list)
    ref: tuple[str, int] | None = None   # ("outcome", attempt id) | ("lookup", lookup id)
    order_id: str | None = None
    evidence: dict = field(default_factory=dict)


def set_aside_filter(alias: str, column: str) -> str:
    """SQL: the answer was not set aside by a conflict resolution (RC1-777, ADR 0028)."""
    return (f"NOT EXISTS (SELECT 1 FROM submission_resolution_evidence sa WHERE sa.{column} = {alias}.{column} "
            "AND sa.role = 'set_aside')")


def verdict(conn: psycopg.Connection, intent_id: str) -> Verdict:
    """Decide from every persisted answer about this intent, whoever recorded it. Call holding the intent row.

    - an order seen and a no-create rejection seen: CREATED_AND_REJECTED (conflict)
    - two different order ids: ORDER_IDS_DIFFER (conflict)
    - a receipt that verifies and one that does not: RECEIPTS_DISAGREE (conflict)
    - only receipts that do not verify: mismatch (AT-27)
    - a verified receipt checked against this intent's hash and dataset: confirm
    - a REJECTED answer with all three guarantees and no order seen: reject
    - otherwise open: nothing proves anything yet.

    Answers a conflict resolution set aside as contradicted by its proof (RC1-777) are adjudicated: they stay in the
    record and are left out here, so recomputing the old contradiction does not reopen it, while any new answer that
    contradicts the proof is a new conflict.
    """
    outcomes = conn.execute(
        "SELECT o.attempt_id, o.classification, o.verified, o.order_id, o.checked_sha256 IS NOT NULL AS checked "
        "FROM submission_attempt_outcomes o JOIN submission_attempts a ON a.id = o.attempt_id "
        f"WHERE a.intent_id = %s AND {set_aside_filter('o', 'attempt_id')} ORDER BY o.attempt_id",
        (intent_id,)).fetchall()
    lookups = conn.execute("SELECT o.lookup_id AS id, o.verified, o.order_id FROM submission_lookup_outcomes o "
                           "JOIN submission_lookups l ON l.id = o.lookup_id "
                           "WHERE l.intent_id = %s AND o.classification = 'FOUND' "
                           f"AND {set_aside_filter('o', 'lookup_id')} ORDER BY o.lookup_id",
                           (intent_id,)).fetchall()
    created = ([("outcome", o["attempt_id"], o["verified"], o["order_id"], o["checked"]) for o in outcomes
                if o["classification"] == "CREATED"]
               + [("lookup", lk["id"], lk["verified"], lk["order_id"], True) for lk in lookups])
    rejected = [o["attempt_id"] for o in outcomes if o["classification"] == "REJECTED"]
    evidence = {"outcomes": sorted({ref for kind, ref, *_ in created if kind == "outcome"} | set(rejected)),
                "lookups": [ref for kind, ref, *_ in created if kind == "lookup"]}
    verified = [c for c in created if c[2]]
    codes = []
    if created and rejected:
        codes.append("CREATED_AND_REJECTED")
    if len({c[3] for c in created}) > 1:
        codes.append("ORDER_IDS_DIFFER")
    if verified and len(verified) != len(created):
        codes.append("RECEIPTS_DISAGREE")
    if codes:
        return Verdict("conflict", codes, evidence=evidence)
    if created and not verified:
        return Verdict("mismatch", ["RECEIPT_MISMATCH"], evidence=evidence)
    usable = [c for c in verified if c[4]]   # 0010 outcomes carry no record of what they were checked against
    if usable:
        kind, ref, _, order_id, _ = usable[-1]
        return Verdict("confirm", ref=(kind, ref), order_id=order_id, evidence=evidence)
    if rejected and not created:
        return Verdict("reject", ref=("outcome", rejected[-1]), evidence=evidence)
    return Verdict("open", evidence=evidence)


def _record_conflict(conn: psycopg.Connection, intent: dict, v: Verdict, trigger_ref: str, actor: str) -> None:
    """Holding the intent row: lock the case row, then the identity key, then record. A reopening, an approval or a
    dispatch for the same PO either committed first (the conflict is then surfaced to it later) or waits and sees it.
    """
    _lock_case_and_identity(conn, intent)
    status = conn.execute("SELECT status FROM submission_intents WHERE id = %s", (intent["id"],)).fetchone()["status"]
    conn.execute(
        "INSERT INTO submission_conflicts (intent_id, case_id, scope, customer_id, po_normalized, intent_status, "
        "codes, evidence, trigger_ref, detected_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (intent_id, trigger_ref) DO NOTHING",
        (intent["id"], intent["case_id"], intent["scope"], intent["customer_id"], intent["po_normalized"], status,
         Jsonb(v.codes), Jsonb(v.evidence), trigger_ref, actor))
    log.error("ALERT submission conflict: case %s intent %s (%s): %s", intent["case_id"], intent["id"], status,
              ",".join(v.codes))
    others = conn.execute(
        "SELECT id, case_id, status FROM submission_intents WHERE scope = %s AND dataset_epoch = %s "
        "AND customer_id = %s AND po_normalized = %s AND id <> %s "
        "AND status NOT IN ('confirmed', 'rejected_no_create')",
        (intent["scope"], intent["dataset_epoch"], intent["customer_id"], intent["po_normalized"],
         intent["id"])).fetchall()
    for o in others:   # committed before this conflict; its next claim holds before any dispatch
        log.error("ALERT submission conflict: open intent %s of case %s (%s) for the same PO will not dispatch",
                  o["id"], o["case_id"], o["status"])


def _late_evidence(conn: psycopg.Connection, intent: dict, trigger_ref: str) -> None:
    """After a non-owner recorded evidence (holding the intent row). A terminal intent stays terminal: the receipt,
    the proof and the uniqueness reservation are kept, and a contradiction is recorded as an audited conflict that
    blocks a new approval of this PO. A non-terminal intent is decided by its next claim, which reads all evidence."""
    if intent["status"] not in TERMINAL:
        return
    v = verdict(conn, str(intent["id"]))
    if v.kind == "conflict":
        _record_conflict(conn, intent, v, trigger_ref, SERVICE_ACTOR)


# --- decisions -------------------------------------------------------------------------------------------------------

def _decide(conn: psycopg.Connection, c: SubmitClaim, intent: dict, v: Verdict, trigger_ref: str,
            check_codes: list[str] | None = None, hook: Hook = _noop) -> Result:
    """Apply a decisive verdict: intent, case and job in this one transaction, with the evidence reference."""
    ref = {"job_id": c.job_id, "intent_id": c.intent_id, "evidence": v.evidence, "trigger": trigger_ref}
    if v.kind == "confirm":
        kind, rid = v.ref
        _set_intent(conn, c.intent_id, "confirmed", confirmed_attempt_id=rid if kind == "outcome" else None,
                    confirmed_lookup_id=rid if kind == "lookup" else None)
        # approved: a pending restore suspect confirmed by its lookup (ADR 0035), the database checks it
        transition(conn, c.case_id, "submitted", actor=SERVICE_ACTOR, reason="destination receipt verified",
                   ref={**ref, "order_id": v.order_id, "confirmed_by": f"{kind}:{rid}"},
                   expect_from=("submitting", "outcome_unknown", "approved"))
        _set_job(conn, c.job_id, "done", None)
        hook("confirm_decided")     # still inside the transaction, holding the case row (RC1-761 race tests)
        return Result("submitted", {"order_id": v.order_id, "confirmed_by": f"{kind}:{rid}"})
    if v.kind == "reject":
        _, rid = v.ref
        row = conn.execute("SELECT http_status, replayed, response FROM submission_attempt_outcomes "
                           "WHERE attempt_id = %s", (rid,)).fetchone()
        body = row["response"] if isinstance(row["response"], dict) else {}
        proof = {"classification": "REJECTED", "no_order_created": True, "no_stock_reserved": True,
                 "attempt_id": rid, "http_status": row["http_status"], "replayed": row["replayed"],
                 "reasons": body.get("reasons") if isinstance(body.get("reasons"), list) else []}
        _set_intent(conn, c.intent_id, "rejected_no_create", proof, rejected_attempt_id=rid)
        codes = [rejection_code(r.get("code") if isinstance(r, dict) else None) for r in proof["reasons"]]
        transition(conn, c.case_id, "submission_rejected", actor=SERVICE_ACTOR,
                   reason="destination rejected the order with a no-create guarantee",
                   ref={**ref, "reasons": codes, "rejected_by": f"outcome:{rid}"},
                   expect_from=("submitting", "outcome_unknown"))
        # RC1-767: invalidate the approval and, unless a conflict is open on the PO, reopen review. Same transaction.
        rec = conn.execute("SELECT submission_record_rejection(%s, %s, %s) AS r",
                           (c.intent_id, SERVICE_ACTOR, Jsonb(codes))).fetchone()["r"]
        _set_job(conn, c.job_id, "done", None)
        detail = {"reasons": codes, "rejected_by": f"outcome:{rid}", "approval_invalidated": rec["approval_id"]}
        if rec["reopening_id"] is not None:
            transition(conn, c.case_id, "draft_ready", actor=SERVICE_ACTOR,
                       reason="reopened for review after a verified no-create rejection",
                       ref={"intent_id": c.intent_id, "approval_id": rec["approval_id"],
                            "reopening_id": rec["reopening_id"], "rejected_by": f"outcome:{rid}"},
                       expect_from=("submission_rejected",))
            detail["reopening_id"] = rec["reopening_id"]
        else:
            detail["reopen_blocked_by"] = rec["conflicts"]
            log.error("ALERT case %s stays submission_rejected: reopening is blocked by submission conflict(s) %s",
                      c.case_id, ",".join(str(x) for x in rec["conflicts"]))
        hook("rejection_decided")   # still inside the transaction: a kill here rolls back all of it
        return Result("rejected", detail)
    # mismatch or conflict: an order exists, but not provably the approved one (or the evidence disagrees)
    reason = "RECEIPT_MISMATCH" if v.kind == "mismatch" else "RECEIPT_CONFLICT"
    if intent["status"] in ("dispatching", "pending"):   # pending: a restore suspect's lookup found an order
        _set_intent(conn, c.intent_id, "outcome_unknown")
    if v.kind == "conflict":
        _record_conflict(conn, intent, v, trigger_ref, SERVICE_ACTOR)
    codes = check_codes if (v.kind == "mismatch" and check_codes) else v.codes
    transition(conn, c.case_id, "submission_hold", actor=SERVICE_ACTOR, reason=reason, ref={**ref, "codes": codes},
               expect_from=OPEN_CASE)
    _set_job(conn, c.job_id, "held", reason)
    log.error("ALERT %s: case %s job %s: %s", reason.lower().replace("_", " "), c.case_id, c.job_id, ",".join(codes))
    return Result("held", {"reason": reason, "codes": codes})


def _exhaust(conn: psycopg.Connection, c: SubmitClaim, intent: dict, reason: str,
             remote_not_before: datetime | None = None, remote_wait_unresolved: bool = False,
             extra: dict | None = None) -> Result:
    """Budget spent: hold the case, keep the intent exactly as it is, and say what is known about the destination."""
    known = remote_outcome(conn, c.intent_id)
    w = _window(conn, c) if c.window_started_at else Window(0, 0)
    ref = {"job_id": c.job_id, "intent_id": c.intent_id, "remote_outcome": known, "intent_status": intent["status"],
           "dispatches": w.dispatches, "lookups": w.lookups, **(extra or {})}
    if _case_status(conn, c.case_id) in OPEN_CASE:
        transition(conn, c.case_id, "submission_hold", actor=SERVICE_ACTOR, reason=reason, ref=ref,
                   expect_from=OPEN_CASE)
    _set_job(conn, c.job_id, "exhausted", reason, remote_not_before=remote_not_before,
             remote_wait_unresolved=remote_wait_unresolved)
    log.warning("submit job %s: %s (remote outcome %s, %s dispatches, %s lookups)", c.job_id, reason, known,
                w.dispatches, w.lookups)
    return Result("exhausted", {"reason": reason, "remote_outcome": known, "dispatches": w.dispatches,
                                "lookups": w.lookups})


def _schedule(conn: psycopg.Connection, c: SubmitClaim, intent: dict, outcome: CreateOutcome, env: Env) -> Result:
    """After an attempt that decided nothing: the next claim's time, or exhaustion (harbor.retry_policy)."""
    w = _window(conn, c)
    throttled = outcome.kind == "THROTTLED"
    plan = policy.next_claim(now=env.clock(), window_started_at=c.window_started_at, dispatches=w.dispatches,
                             lookups=w.lookups, uncertain=_uncertain(conn, c.intent_id),
                             retry_after=outcome.retry_after if throttled else None,
                             retry_problem=outcome.retry_problem if throttled else None, draw=env.draw(),
                             retry_until=outcome.retry_until if throttled else None)
    if plan.exhaust:
        return _exhaust(conn, c, intent, plan.exhaust, plan.remote_not_before, plan.remote_wait_unresolved)
    reason = "THROTTLED" if throttled else "OUTCOME_UNKNOWN"
    _set_job(conn, c.job_id, "retry_scheduled", reason, not_before=plan.at, remote_not_before=plan.remote_not_before)
    return Result("retry_scheduled", {"reason": reason, "not_before": plan.at.isoformat(),
                                      "retry_after": outcome.retry_after if throttled else None,
                                      "detail": outcome.detail, "dispatches": w.dispatches})


# --- 1. begin --------------------------------------------------------------------------------------------------------

def _claims_without_pause(conn: psycopg.Connection, c: SubmitClaim) -> int:
    """Claims in this budget window that may have been lost before dispatch: every claim, less the earlier claims of
    this same window that a pause parked (their hold row committed with the hold). A claim that died before its hold
    committed left no row and still counts; rows from an earlier window never count against this one."""
    parked = conn.execute(
        "SELECT count(*) AS n FROM dispatch_pause_holds WHERE job_id = %s AND window_started_at = %s "
        "AND fencing_token < %s AND disposition = 'parked'",
        (c.job_id, c.window_started_at, c.token)).fetchone()["n"]
    return c.window_claims - parked


def _hold_before_dispatch(conn, c: SubmitClaim, intent: dict, reason: str, detail: dict) -> Result:
    """Refused before any call of this claim. The job is held and the case leaves its open state for
    `submission_hold` so nothing treats it as queued."""
    dispatched = intent["status"] != "pending"
    ref = {"job_id": c.job_id, "intent_id": c.intent_id, "dispatched": dispatched, **detail}
    transition(conn, c.case_id, "submission_hold", actor=SERVICE_ACTOR, reason=reason, ref=ref, expect_from=OPEN_CASE)
    if intent["status"] == "dispatching":
        _set_intent(conn, c.intent_id, "outcome_unknown")
    _set_job(conn, c.job_id, "held", reason)
    log.warning("submit job %s: %s before dispatch; no call was sent by this claim", c.job_id, reason)
    return Result("held", {"reason": reason, "dispatched": dispatched, **detail})


def _withhold(conn: psycopg.Connection, c: SubmitClaim, intent: dict, pause_id: int, env: Env,
              hook: Hook) -> Result:
    """Dispatch is paused and this claim would POST. Authorize nothing; keep the intent and the case as they are.

    - No uncertain send (intent pending, or every attempt proven not created): park the job until dispatch resumes.
    - An uncertain send: schedule a lookup-only claim within the existing lookup budget and window, or exhaust them.
    Either way one dispatch_pause_holds row, in this transaction, records which pause stopped which claim."""
    w = _window(conn, c)
    extra = {"dispatch_paused": pause_id}
    not_before = None
    if not _uncertain(conn, c.intent_id):
        disposition = "parked"
        _set_job(conn, c.job_id, "held", dispatch_control.PARKED)
        result = Result("held", {"reason": dispatch_control.PARKED, "pause_event_id": pause_id})
    else:
        remote = conn.execute("SELECT remote_not_before FROM jobs WHERE id = %s", (c.job_id,)).fetchone()
        plan = policy.next_lookup_only(now=env.clock(), window_started_at=c.window_started_at, lookups=w.lookups,
                                       draw=env.draw(), remote_not_before=remote["remote_not_before"])
        if plan.exhaust:
            disposition = "exhausted"
            result = _exhaust(conn, c, intent, plan.exhaust, extra=extra)
        else:
            disposition, not_before = "lookup_scheduled", plan.at
            _set_job(conn, c.job_id, "retry_scheduled", dispatch_control.LOOKUP_ONLY, not_before=plan.at)
            result = Result("retry_scheduled", {"reason": dispatch_control.LOOKUP_ONLY, "pause_event_id": pause_id,
                                                "not_before": plan.at.isoformat(), "lookups": w.lookups})
    conn.execute(
        "INSERT INTO dispatch_pause_holds (job_id, fencing_token, window_started_at, intent_id, case_id, scope, "
        "pause_event_id, disposition, intent_status, not_before) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (c.job_id, c.token, c.window_started_at, c.intent_id, c.case_id, intent["scope"], pause_id, disposition,
         intent["status"], not_before))
    hook("withheld")    # still inside the transaction: a kill here leaves no hold row and the claim still counts
    log.warning("submit job %s: dispatch paused (event %s); no POST authorized; %s", c.job_id, pause_id,
                disposition)
    return result


def _fence(conn: psycopg.Connection, c: SubmitClaim, intent: dict, event_id: int, env: Env, hook: Hook) -> Result:
    """A reset retired the intent's dataset epoch and this claim would POST (RC1-774, ADR 0031 section 7). Authorize
    nothing, ever, for this intent:

    - No uncertain send: hold the job (DATASET_RETIRED); the case goes to submission_hold. Nothing resumes it.
    - An uncertain send: schedule a lookup-only claim within the existing lookup budget and window, or exhaust them.
      The old dataset stays readable, so its lookups can still settle what happened.
    Either way one dataset_fence_holds row, in this transaction, records which reset stopped which claim."""
    extra = {"dataset_retired": event_id, "dataset_epoch": intent["dataset_epoch"]}
    not_before = None
    if not _uncertain(conn, c.intent_id):
        disposition = "held"
        result = _hold_before_dispatch(conn, c, intent, datasets.FENCED, extra)
    else:
        w = _window(conn, c)
        remote = conn.execute("SELECT remote_not_before FROM jobs WHERE id = %s", (c.job_id,)).fetchone()
        plan = policy.next_lookup_only(now=env.clock(), window_started_at=c.window_started_at, lookups=w.lookups,
                                       draw=env.draw(), remote_not_before=remote["remote_not_before"])
        if plan.exhaust:
            disposition = "exhausted"
            result = _exhaust(conn, c, intent, plan.exhaust, extra=extra)
        else:
            disposition, not_before = "lookup_scheduled", plan.at
            _set_job(conn, c.job_id, "retry_scheduled", datasets.LOOKUP_ONLY, not_before=plan.at)
            result = Result("retry_scheduled", {"reason": datasets.LOOKUP_ONLY, **extra,
                                                "not_before": plan.at.isoformat(), "lookups": w.lookups})
    conn.execute(
        "INSERT INTO dataset_fence_holds (job_id, fencing_token, window_started_at, intent_id, case_id, scope, "
        "dataset_epoch, event_id, disposition, intent_status, not_before) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (c.job_id, c.token, c.window_started_at, c.intent_id, c.case_id, intent["scope"], intent["dataset_epoch"],
         event_id, disposition, intent["status"], not_before))
    hook("fenced")
    log.warning("submit job %s: dataset epoch %s retired (event %s); no POST authorized; %s", c.job_id,
                intent["dataset_epoch"], event_id, disposition)
    return result


def _start_attempt(conn: psycopg.Connection, c: SubmitClaim, intent: dict, env: Env = DEFAULT_ENV,
                   hook: Hook = _noop) -> Attempt | Result:
    """Authorize one POST of the stored bytes under the stored key, committed with the caller's transaction. The only
    writer of submission_attempts: every dispatch path (first attempt, same-key retry, fall-through after a lookup,
    a reclaimed or resumed job) authorizes here."""
    body = canonical_bytes(intent["command"])
    body_sha = sha256_bytes(body)
    stored = intent["command_sha256"].strip()
    if body_sha != stored:
        return _hold_before_dispatch(conn, c, intent, "COMMAND_HASH_MISMATCH",
                                     {"stored_sha256": stored, "bytes_sha256": body_sha})
    _lock_case_and_identity(conn, intent)
    blocking = open_conflicts(conn, intent)
    if blocking:
        return _hold_before_dispatch(conn, c, intent, "SUBMISSION_CONFLICT", {"conflicts": blocking})
    retired = datasets.dispatch_fence(conn, intent)   # the dataset lock, shared, held to commit; before the pause
    if retired is not None:
        return _fence(conn, c, intent, retired, env, hook)
    pause_id = dispatch_control.authorization_check(conn, intent["scope"])   # last lock; held to commit
    if pause_id is not None:
        return _withhold(conn, c, intent, pause_id, env, hook)
    hook("authorizing")   # test seam: holding the shared control lock, about to write the attempt row
    number = conn.execute("SELECT count(*) + 1 AS n FROM submission_attempts WHERE intent_id = %s",
                          (c.intent_id,)).fetchone()["n"]
    attempt_id = conn.execute(
        "INSERT INTO submission_attempts (intent_id, attempt_no, job_id, fencing_token, idempotency_key, "
        "command_sha256, body_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (c.intent_id, number, c.job_id, c.token, intent["idempotency_key"], stored, body_sha)).fetchone()["id"]
    if intent["status"] != "dispatching":
        _set_intent(conn, c.intent_id, "dispatching")
    if _case_status(conn, c.case_id) == "approved":
        transition(conn, c.case_id, "submitting", actor=SERVICE_ACTOR, reason="submission dispatch authorized",
                   ref={"job_id": c.job_id, "intent_id": c.intent_id, "attempt_id": attempt_id},
                   expect_from=("approved",))
    return Attempt(attempt_id, number, body, intent["idempotency_key"])


def begin(conn: psycopg.Connection, c: SubmitClaim, env: Env = DEFAULT_ENV,
          hook: Hook = _noop) -> Attempt | LookupAuth | Result:
    with conn.transaction():
        fence(conn, c)
        intent = _lock_intent(conn, c.intent_id)
        if intent["status"] in TERMINAL:   # decided while the job still ran: leave every state alone and say so
            reason = f"INTENT_ALREADY_{intent['status'].upper()}"
            _set_job(conn, c.job_id, "held", reason)
            return Result("held", {"reason": reason})
        if intent["status"] != "pending":
            # Persisted evidence first: budgets and the deadline limit network work, never a decision already proven.
            v = verdict(conn, c.intent_id)
            if v.kind != "open":
                return _decide(conn, c, intent, v, f"claim:{c.job_id}:{c.token}", hook=hook)
        if policy.window_over(env.clock(), c.window_started_at):
            return _exhaust(conn, c, intent, policy.EXHAUSTED)
        if intent["status"] == "pending":
            claims = _claims_without_pause(conn, c)
            if claims > MAX_CLAIMS:
                return _hold_before_dispatch(conn, c, intent, "WORKER_LOST_BEFORE_DISPATCH", {"claims": claims})
            if restore_unlooked(conn, c.intent_id):   # RC1-784: ask the destination before the first POST
                if _window(conn, c).lookups >= policy.MAX_LOOKUPS:
                    return _exhaust(conn, c, intent, policy.EXHAUSTED)
                return _authorize_lookup(conn, c, intent)
            return _start_attempt(conn, c, intent, env, hook)
        w = _window(conn, c)
        if _uncertain(conn, c.intent_id):
            if w.lookups >= policy.MAX_LOOKUPS:
                return _exhaust(conn, c, intent, policy.EXHAUSTED)
            return _authorize_lookup(conn, c, intent)
        if w.dispatches >= policy.MAX_DISPATCHES:
            return _exhaust(conn, c, intent, policy.EXHAUSTED)
        return _start_attempt(conn, c, intent, env, hook)


# --- 2. lookup -------------------------------------------------------------------------------------------------------

def after_lookup(conn: psycopg.Connection, c: SubmitClaim, auth: LookupAuth, lk: LookupOutcome, check: ReceiptCheck,
                 env: Env = DEFAULT_ENV, hook: Hook = _noop) -> Attempt | Result:
    """Record the lookup and decide. Not found proves nothing: authorize the same key and bytes, if the budget
    allows a POST; otherwise this was the final lookup."""
    try:
        with conn.transaction():
            fence(conn, c)
            intent = _lock_intent(conn, c.intent_id)
            if intent["status"] not in IN_FLIGHT and not (intent["status"] == "pending"
                                                          and restore_suspect(conn, c.intent_id)):
                raise StaleClaim(f"intent {c.intent_id} is {intent['status']}")
            lookup_id = _record_lookup(conn, c, auth, lk, check, applied=True)
            v = verdict(conn, c.intent_id)
            if v.kind != "open":
                return _decide(conn, c, intent, v, f"lookup:{lookup_id}", check.codes, hook)
            w = _window(conn, c)
            if w.dispatches >= policy.MAX_DISPATCHES or policy.window_over(env.clock(), c.window_started_at):
                return _exhaust(conn, c, intent, policy.EXHAUSTED)
            return _start_attempt(conn, c, intent, env, hook)
    except StaleClaim:
        with conn.transaction():
            intent = _lock_intent(conn, c.intent_id)
            lookup_id = _record_lookup(conn, c, auth, lk, check, applied=False)
            _late_evidence(conn, intent, f"lookup:{lookup_id}")
        log.warning("submit job %s: claim taken over; lookup %s kept as evidence", c.job_id, lookup_id)
        return Result("stale", {"lookup_id": lookup_id, "classification": lk.kind})


# --- 3. dispatch -----------------------------------------------------------------------------------------------------

def dispatch(adapter: ErpAdapter, command: dict, command_sha256: str, dataset: str, body: bytes,
             key: str) -> tuple[CreateOutcome, ReceiptCheck]:
    """Send the bytes and check a CREATED receipt against the stored command, hash and dataset. Pure apart from the
    one HTTP call, so the measurement uses exactly this function."""
    outcome = adapter.send_order(body, key)
    if outcome.kind != "CREATED":
        return outcome, ReceiptCheck()
    return outcome, verify_receipt(command, outcome.body, expected_sha256=command_sha256, expected_dataset=dataset)


def look_up(adapter: ErpAdapter, intent: dict) -> tuple[LookupOutcome, ReceiptCheck]:
    """Look the order up by external reference and check a found receipt exactly like a create receipt."""
    sha = intent["command_sha256"].strip()
    lk = adapter.lookup_by_external_reference(intent["dataset"], intent["external_ref"])
    if lk.kind != "FOUND":
        return lk, ReceiptCheck()
    return lk, verify_receipt(intent["command"], lk.body, expected_sha256=sha, expected_dataset=intent["dataset"])


# --- 4. outcome ------------------------------------------------------------------------------------------------------

def finish(conn: psycopg.Connection, c: SubmitClaim, attempt: Attempt, outcome: CreateOutcome,
           check: ReceiptCheck, env: Env = DEFAULT_ENV, hook: Hook = _noop) -> Result:
    """Case events, job reasons, results and logs carry identifiers, classifications and stable codes only. What the
    destination actually said stays in the outcome row (and, for a rejection, the intent's proof)."""
    try:
        with conn.transaction():
            fence(conn, c)
            intent = _lock_intent(conn, c.intent_id)
            if intent["status"] != "dispatching":
                raise StaleClaim(f"intent {c.intent_id} is {intent['status']}")
            row = _outcome_row(outcome, check, intent["command_sha256"].strip(), intent["dataset"])
            record_outcome(conn, attempt.id, c.token, row, applied=True)
            v = verdict(conn, c.intent_id)
            if v.kind != "open":
                return _decide(conn, c, intent, v, f"outcome:{attempt.id}", check.codes, hook)
            kind = outcome.kind
            if kind in ("CONFLICT", "INVALID"):
                # Nothing was created by this request, but that is not a no-create proof for the logical order (an
                # order may exist under another key), so the intent keeps its reservation.
                reason = f"{kind}:{outcome.detail or 'unspecified'}"
                _set_intent(conn, c.intent_id, "outcome_unknown")
                transition(conn, c.case_id, "submission_hold", actor=SERVICE_ACTOR, reason=reason,
                           ref={"job_id": c.job_id, "intent_id": c.intent_id, "attempt_id": attempt.id,
                                "classification": kind, "http_status": outcome.status, "detail": outcome.detail},
                           expect_from=OPEN_CASE)
                _set_job(conn, c.job_id, "held", reason)
                log.warning("submit job %s: %s; held", c.job_id, reason)
                return Result("held", {"reason": reason})
            if kind == "UNKNOWN":
                _set_intent(conn, c.intent_id, "outcome_unknown")
                intent = {**intent, "status": "outcome_unknown"}
                if _case_status(conn, c.case_id) == "submitting":
                    transition(conn, c.case_id, "outcome_unknown", actor=SERVICE_ACTOR, reason="OUTCOME_UNKNOWN",
                               ref={"job_id": c.job_id, "intent_id": c.intent_id, "attempt_id": attempt.id,
                                    "classification": kind, "http_status": outcome.status,
                                    "detail": outcome.detail}, expect_from=("submitting",))
            # THROTTLED: proven not created by this request; the intent stays dispatching, the case where it is.
            return _schedule(conn, c, intent, outcome, env)
    except StaleClaim:
        # Ownership was lost; the answer is still evidence. Recorded holding the intent row, like every other.
        with conn.transaction():
            intent = _lock_intent(conn, c.intent_id)
            row = _outcome_row(outcome, check, intent["command_sha256"].strip(), intent["dataset"])
            record_outcome(conn, attempt.id, c.token, row, applied=False)
            _late_evidence(conn, intent, f"outcome:{attempt.id}")
        log.warning("submit job %s: claim taken over; outcome %s of attempt %s kept as evidence", c.job_id,
                    outcome.kind, attempt.id)
        return Result("stale", {"classification": outcome.kind, "attempt_id": attempt.id})


# --- the loop step ---------------------------------------------------------------------------------------------------

def _logged(c: SubmitClaim, result: Result) -> Result:
    log.info("submit job %s: %s %s", c.job_id, result.action, json.dumps(result.detail, default=str))
    return result


def process(conn: psycopg.Connection, adapter: ErpAdapter, c: SubmitClaim, hook: Hook = _noop,
            env: Env = DEFAULT_ENV) -> Result:
    hook("claimed")
    step = begin(conn, c, env, hook)
    if isinstance(step, Result):
        return _logged(c, step)
    intent = conn.execute("SELECT command, command_sha256, dataset, external_ref FROM submission_intents "
                          "WHERE id = %s", (c.intent_id,)).fetchone()
    if isinstance(step, LookupAuth):
        lk, check = look_up(adapter, intent)
        hook("looked_up")
        step = after_lookup(conn, c, step, lk, check, env, hook)
        if isinstance(step, Result):
            return _logged(c, step)
    hook("started")
    outcome, check = dispatch(adapter, intent["command"], intent["command_sha256"].strip(), intent["dataset"],
                              step.body, step.key)
    hook("sent")
    return _logged(c, finish(conn, c, step, outcome, check, env, hook))


def work_one(conn: psycopg.Connection, adapter: ErpAdapter, hook: Hook = _noop, env: Env = DEFAULT_ENV,
             lease_seconds: float = LEASE_SECONDS) -> Result | None:
    """Claim and process one submit job on an autocommit connection. None when none is claimable."""
    c = claim(conn, lease_seconds)
    if c is None:
        return None
    return process(conn, adapter, c, hook, env)
