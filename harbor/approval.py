"""Approve the exact revision (PRD AP-02..05, SU-01/02; RC1-747, ADR 0019).

One transaction, in the shared lock order (ADR 0017): the case row FOR NO KEY UPDATE, then (inside
`approval_readiness`) the identity keys and `clock_timestamp()`. It compares every value the client confirmed with
what the server recomputes, then writes the approval, the immutable intent, its `submit` job and the request record,
and moves the case to `approved` through `harbor.states.transition`. Any refusal writes nothing.

Requests: an exact replay (same actor, request id and fingerprint) returns the original result whatever the case has
done since; the same request id with another fingerprint is REQUEST_ID_REUSED. A second approver confirming the
revision that is already approved gets the existing intent and is recorded as a confirmation, not as the approver.

The preview is advisory: a coherent snapshot for the screen (RC1-760). Approval repeats every check under its locks.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

import psycopg
from psycopg import IsolationLevel
from psycopg.types.json import Jsonb

from harbor.db import connect
from harbor.draft_views import effective_view
from harbor.draft_views import lines as draft_lines
from harbor.hashing import sha256_json
from harbor.readiness import approval_readiness
from harbor.revisions import current, reference, stale
from harbor.states import transition
from harbor.submission import Inputs, NotBuildable, build_business, business_of, command

FINGERPRINT_VERSION = "approve-1"
WITH_INTENT = ("approved", "submitting", "outcome_unknown", "submission_hold",
               "submitted")   # an active or confirmed intent exists
CONCURRENCY_REFUSALS = {"VALIDATION_PENDING", "NOT_REVIEWABLE"}
INTENT_INDEXES = {"submission_intents_one_open_per_po", "submission_intents_one_open_per_ref",
                  "submission_intents_one_open_per_case"}
# Database guards behind the checks below (migration 0012, RC1-767). The application refuses first; these make the
# same refusals hold for any path that reaches the tables.
TRIGGER_REFUSALS = {
    "submission_intents_no_conflict": "SUBMISSION_CONFLICT",
    "submission_intents_prior_closed": "PRIOR_SUBMISSION_UNRESOLVED",
    "approvals_after_carry_forward": "CARRY_FORWARD_REQUIRED",
    # The dataset gate (migration 0019, RC1-774), repeated under the same shared dataset lock readiness took.
    "submission_intents_dataset_unbound": "DATASET_UNBOUND",
    "submission_intents_dataset_not_owned": "DATASET_NOT_OWNED",
    "submission_intents_dataset_retired": "DATASET_RETIRED",
    "submission_intents_dataset_seeding_pending": "DATASET_SEEDING_PENDING",
    "submission_intents_dataset_mismatch": "DATASET_MISMATCH",
}
# Readiness refusals that have their own error code (RC1-749, RC1-767), checked in this order.
OWN_CODE = ("DATASET_NOT_OWNED", "DATASET_UNBOUND", "DATASET_RETIRED", "DATASET_SEEDING_PENDING", "DATASET_MISMATCH",
            "CARRY_FORWARD_REQUIRED", "SUBMISSION_CONFLICT")

Hook = Callable[[str], None]


class ApprovalRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


@dataclass(frozen=True)
class Confirmation:
    """What the approver saw and confirms. Compared with the server's values, never trusted."""
    revision: int
    report_id: int
    payload_sha256: str
    client_request_id: str


def fingerprint(scope: str, case_id: str, c: Confirmation) -> str:
    return sha256_json([FINGERPRINT_VERSION, scope, str(case_id), c.revision, c.report_id, c.payload_sha256])


# --- reads -----------------------------------------------------------------------------------------------------------

def _latest_report(conn: psycopg.Connection, revision_id: int) -> dict | None:
    return conn.execute(
        "SELECT id, revision_id, ruleset_version, reference_version, facts, facts_observed_at, report, report_sha256, "
        "complete, approvable, validated_at FROM validation_reports WHERE revision_id = %s ORDER BY id DESC LIMIT 1",
        (revision_id,)).fetchone()


def _inputs(conn: psycopg.Connection, case_id: str, scope: str, head: dict, report: dict) -> Inputs:
    ident = conn.execute("SELECT * FROM case_identities WHERE case_id = %s", (case_id,)).fetchone()
    return Inputs(case_id=str(case_id), scope=scope, revision=head, report=report, identity=ident)


def _prior_external_ref(conn: psycopg.Connection, ident: dict | None) -> str | None:
    """The reference an earlier intent for this identity used: a replacement keeps it (SU-07)."""
    if ident is None or ident["customer_id"] is None:
        return None
    row = conn.execute("SELECT external_ref FROM submission_intents WHERE scope = %s AND dataset_epoch = %s "
                       "AND customer_id = %s AND po_normalized = %s ORDER BY created_at LIMIT 1",
                       (ident["scope"], ident["dataset_epoch"], ident["customer_id"],
                        ident["po_normalized"])).fetchone()
    return None if row is None else row["external_ref"]


def _open_intent_elsewhere(conn: psycopg.Connection, case_id: str, ident: dict | None) -> dict | None:
    if ident is None or ident["customer_id"] is None:
        return None
    return conn.execute(
        "SELECT id, case_id, status FROM submission_intents WHERE scope = %s AND dataset_epoch = %s "
        "AND customer_id = %s AND po_normalized = %s AND status <> 'rejected_no_create' AND case_id <> %s",
        (ident["scope"], ident["dataset_epoch"], ident["customer_id"], ident["po_normalized"], case_id)).fetchone()


def _submission_conflict(conn: psycopg.Connection, ident: dict | None) -> dict | None:
    """An audited conflict about any submission of this PO (RC1-749): the destination may hold an order the evidence
    cannot pin down, so nothing new is approved for it. Resolving one is an operator action (RC1-750). Approval reads
    it in readiness, under the identity lock (`harbor.readiness.submission_conflict`)."""
    if ident is None or ident["customer_id"] is None:
        return None
    return conn.execute("SELECT id, case_id FROM submission_conflicts WHERE scope = %s AND dataset_epoch = %s "
                        "AND customer_id = %s AND po_normalized = %s ORDER BY id LIMIT 1",
                        (ident["scope"], ident["dataset_epoch"], ident["customer_id"],
                         ident["po_normalized"])).fetchone()


def _active(conn: psycopg.Connection, case_id: str) -> dict | None:
    """The approval whose intent is open or confirmed for this case."""
    return conn.execute(
        "SELECT a.*, i.id AS intent_id FROM approvals a JOIN submission_intents i ON i.approval_id = a.id "
        "WHERE a.case_id = %s AND i.status <> 'rejected_no_create' ORDER BY a.approved_at DESC LIMIT 1",
        (case_id,)).fetchone()


def _result(conn: psycopg.Connection, approval_id, intent_id, outcome: str, replayed: bool) -> dict:
    a = conn.execute("SELECT * FROM approvals WHERE id = %s", (approval_id,)).fetchone()
    i = conn.execute("SELECT id, status, dataset, external_ref, external_ref_version, idempotency_key, "
                     "business_sha256, command_sha256 FROM submission_intents WHERE id = %s", (intent_id,)).fetchone()
    job = conn.execute("SELECT id, state FROM jobs WHERE intent_id = %s AND kind = 'submit'", (intent_id,)).fetchone()
    case = conn.execute("SELECT status FROM cases WHERE id = %s", (a["case_id"],)).fetchone()
    return {
        "outcome": outcome, "replayed": replayed, "case_status": case["status"],
        "approval": {"id": str(a["id"]), "case_id": str(a["case_id"]), "revision": a["revision_number"],
                     "report_id": a["report_id"], "payload_sha256": a["business_sha256"].strip(),
                     "command_sha256": a["command_sha256"].strip(), "approved_by": a["approved_by"],
                     "approved_at": a["approved_at"].isoformat(),
                     "facts_observed_at": a["facts_observed_at"].isoformat(),
                     "facts_age_seconds": float(a["facts_age_seconds"])},
        "intent": {"id": str(i["id"]), "status": i["status"], "dataset": i["dataset"],
                   "external_ref": i["external_ref"], "external_ref_version": i["external_ref_version"],
                   "idempotency_key": i["idempotency_key"], "business_sha256": i["business_sha256"].strip(),
                   "command_sha256": i["command_sha256"].strip()},
        "job": None if job is None else {"id": job["id"], "state": job["state"]},
    }


def _replay(conn: psycopg.Connection, actor: str, c: Confirmation, fp: str) -> dict | None:
    row = conn.execute("SELECT fingerprint, outcome, approval_id, intent_id FROM approval_requests "
                       "WHERE actor = %s AND client_request_id = %s", (actor, c.client_request_id)).fetchone()
    if row is None:
        return None
    if row["fingerprint"].strip() != fp:
        raise ApprovalRefused(409, "REQUEST_ID_REUSED", "This client request id was already used for a different "
                                                        "approval request. Send a new id for a new request.")
    outcome = "approved" if row["outcome"] == "approved" else "already_approved"
    return _result(conn, row["approval_id"], row["intent_id"], outcome, replayed=True)


def _record_request(conn: psycopg.Connection, *, actor: str, c: Confirmation, fp: str, scope: str, case_id: str,
                    outcome: str, approval_id, intent_id, request_id: str | None) -> None:
    conn.execute("INSERT INTO approval_requests (actor, client_request_id, fingerprint, scope, case_id, outcome, "
                 "approval_id, intent_id, request_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                 (actor, c.client_request_id, fp, scope, case_id, outcome, approval_id, intent_id, request_id))


# --- approve ---------------------------------------------------------------------------------------------------------

def _check_shape(c: Confirmation) -> None:
    if not 8 <= len(c.client_request_id) <= 200:
        raise ApprovalRefused(400, "CLIENT_REQUEST_ID_REQUIRED", "client_request_id must be 8-200 characters.")
    if len(c.payload_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in c.payload_sha256):
        raise ApprovalRefused(400, "BAD_HASH", "payload_sha256 must be 64 lowercase hex digits.")


def approve(database_url: str, case_id: str, *, scope: str, actor: str, confirmation: Confirmation,
            request_id: str | None = None, hook: Hook | None = None) -> tuple[int, dict]:
    """Returns (HTTP status, body): 201 for a new approval, 200 for a replay or an existing approval of the same
    revision. Raises ApprovalRefused or RevisionRefused (the RC1-746 409 body) and writes nothing."""
    hook = hook or (lambda point: None)
    c = confirmation
    _check_shape(c)
    case_id = str(case_id)
    fp = fingerprint(scope, case_id, c)
    with connect(database_url) as conn:
        if conn.execute("SELECT 1 FROM cases WHERE id = %s AND scope = %s", (case_id, scope)).fetchone() is None:
            raise ApprovalRefused(404, "NOT_FOUND", "No such case.")
        hit = _replay(conn, actor, c, fp)
        if hit is not None:
            return 200, hit
    try:
        with connect(database_url) as conn:
            with conn.transaction():
                created = _approve_locked(conn, case_id, scope=scope, actor=actor, c=c, fp=fp, request_id=request_id,
                                          hook=hook)
                if created[0] != 201:
                    return created
                hook("approval_before_commit")
            hook("approval_after_commit")
            return 201, _result(conn, created[1], created[2], "approved", replayed=False)
    except psycopg.errors.UniqueViolation as err:
        name = err.diag.constraint_name
        if name == "approval_requests_pkey":
            # The same actor and request id won on another case (the case lock does not serialize two cases).
            with connect(database_url) as conn:
                hit = _replay(conn, actor, c, fp)
            if hit is not None:
                return 200, hit
            raise ApprovalRefused(409, "REQUEST_ID_REUSED", "This client request id is in use by another "
                                                            "request.") from None
        if name in INTENT_INDEXES:
            raise ApprovalRefused(409, "PRIOR_SUBMISSION_UNRESOLVED", "Another submission for this customer and PO "
                                                                      "is open or confirmed.") from None
        raise
    except psycopg.errors.CheckViolation as err:
        code = TRIGGER_REFUSALS.get(err.diag.constraint_name)
        if code is None:
            raise
        raise ApprovalRefused(409, code, "The database refused this approval.") from None


def _approve_locked(conn: psycopg.Connection, case_id: str, *, scope: str, actor: str, c: Confirmation, fp: str,
                    request_id: str | None, hook: Hook) -> tuple:
    case = conn.execute("SELECT status FROM cases WHERE id = %s AND scope = %s FOR NO KEY UPDATE",
                        (case_id, scope)).fetchone()
    if case is None:
        raise ApprovalRefused(404, "NOT_FOUND", "No such case.")
    hit = _replay(conn, actor, c, fp)
    if hit is not None:
        return 200, hit
    if case["status"] in WITH_INTENT:
        return _confirm(conn, case_id, case["status"], scope=scope, actor=actor, c=c, fp=fp, request_id=request_id)

    ready = approval_readiness(conn, case_id, c.revision, lock=True)
    if ready.refusals:
        codes = {r["code"] for r in ready.refusals}
        if "STALE_REVISION" in codes:
            raise stale(conn, case_id, c.revision)
        for code in OWN_CODE:
            if code in codes:
                [r] = [r for r in ready.refusals if r["code"] == code]
                raise ApprovalRefused(409, code, r["message"], r.get("detail"))
        raise ApprovalRefused(409 if codes & CONCURRENCY_REFUSALS else 422, "NOT_READY",
                              "This revision cannot be approved now.", {"refusals": ready.refusals,
                                                                        "revision": ready.revision,
                                                                        "report_id": ready.report_id})
    if c.report_id != ready.report_id:
        raise ApprovalRefused(409, "REPORT_SUPERSEDED", "A newer validation of this revision exists; review it.",
                              {"current_report_id": ready.report_id})
    head = current(conn, case_id)
    report = _latest_report(conn, head["id"])
    inputs = _inputs(conn, case_id, scope, head, report)
    other = _open_intent_elsewhere(conn, case_id, inputs.identity)
    if other is not None:
        raise ApprovalRefused(409, "PRIOR_SUBMISSION_UNRESOLVED", "Another case's submission for this customer and "
                                                                  "PO is open or confirmed.",
                              {"case_id": str(other["case_id"]), "intent_status": other["status"]})
    try:
        business = build_business(inputs, reuse_external_ref=_prior_external_ref(conn, inputs.identity))
    except NotBuildable as err:
        # The problems quote values; they are shown with auth in the preview (`unbuildable`), not in this refusal.
        raise ApprovalRefused(422, err.code, "The approved revision does not make a complete order. The approval "
                                             "preview lists what is missing.",
                              {"problem_count": len(err.problems)}) from None
    if business.sha256 != c.payload_sha256:
        raise ApprovalRefused(409, "PAYLOAD_CHANGED", "The payload you confirmed is not the one this revision makes "
                                                      "now. Review the current payload.",
                              {"payload_sha256": business.sha256, "payload": business.payload})

    now = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    approval_id, intent_id = uuid.uuid4(), uuid.uuid4()
    cmd = command(business.payload, case_id=case_id, revision=head["number"], approval_id=str(approval_id))
    if business_of(cmd) != business.payload:   # the command is the confirmed payload plus traceability, nothing else
        raise RuntimeError("command does not reduce to the approved business payload")
    cmd_sha = sha256_json(cmd)
    facts = report["facts"]
    versions = {"reference": report["reference_version"],
                "reference_files": report["report"].get("reference_versions"),
                "facts": facts.get("versions"), "dataset": business.dataset,
                "erp_reference_version": (facts.get("detail") or {}).get("reference_version")}
    ident = inputs.identity
    conn.execute(
        "INSERT INTO approvals (id, case_id, scope, revision_id, revision_number, revision_sha256, report_id, "
        "report_sha256, ruleset_version, reference_versions, facts_observed_at, facts_age_seconds, business_sha256, "
        "command_sha256, approved_by, approved_at, client_request_id, request_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (approval_id, case_id, scope, head["id"], head["number"], head["payload_sha256"], report["id"],
         report["report_sha256"], report["ruleset_version"], Jsonb(versions), report["facts_observed_at"],
         round((now - report["facts_observed_at"]).total_seconds(), 3), business.sha256, cmd_sha, actor, now,
         c.client_request_id, request_id))
    conn.execute(
        "INSERT INTO submission_intents (id, approval_id, case_id, scope, customer_id, po_normalized, dataset, "
        "external_ref, external_ref_version, idempotency_key, command, business_sha256, command_sha256) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (intent_id, approval_id, case_id, scope, ident["customer_id"], ident["po_normalized"], business.dataset,
         business.external_ref, "xref-1", f"harbor-intent-{intent_id}", Jsonb(cmd), business.sha256, cmd_sha))
    conn.execute("INSERT INTO jobs (case_id, kind, intent_id, requested_by) VALUES (%s, 'submit', %s, %s)",
                 (case_id, intent_id, actor))
    transition(conn, case_id, "approved", actor=actor, reason=f"approved revision {head['number']}",
               ref={"approval_id": str(approval_id), "intent_id": str(intent_id)}, expect_from=("draft_ready",))
    _record_request(conn, actor=actor, c=c, fp=fp, scope=scope, case_id=case_id, outcome="approved",
                    approval_id=approval_id, intent_id=intent_id, request_id=request_id)
    return 201, approval_id, intent_id


def _confirm(conn: psycopg.Connection, case_id: str, status: str, *, scope: str, actor: str, c: Confirmation,
             fp: str, request_id: str | None) -> tuple[int, dict]:
    """The case already has an open or confirmed intent. The same confirmation gets that intent; anything else is
    refused. Neither creates an approval or an intent."""
    active = _active(conn, case_id)
    if active is None:
        raise ApprovalRefused(409, "NOT_READY", f"The case is {status} without an open approval.",
                              {"refusals": [{"code": "NOT_REVIEWABLE", "message": f"The case is {status}."}]})
    same = (active["revision_number"], active["report_id"], active["business_sha256"].strip()) == \
        (c.revision, c.report_id, c.payload_sha256)
    if not same:
        raise ApprovalRefused(409, "ALREADY_APPROVED", "A different confirmation of this case is already approved; "
                                                       "it cannot be approved again.",
                              {"approval": {"revision": active["revision_number"], "report_id": active["report_id"],
                                            "payload_sha256": active["business_sha256"].strip(),
                                            "approved_at": active["approved_at"].isoformat()},
                               "case_status": status})
    _record_request(conn, actor=actor, c=c, fp=fp, scope=scope, case_id=case_id, outcome="confirmed_existing",
                    approval_id=active["id"], intent_id=active["intent_id"], request_id=request_id)
    return 200, _result(conn, active["id"], active["intent_id"], "already_approved", replayed=False)


# --- preview ---------------------------------------------------------------------------------------------------------

_HEADER = ("buyer_name", "buyer_account", "po_number", "ship_to", "requested_date", "currency", "stated_subtotal")
_LINE = ("item_code", "description", "quantity", "unit", "unit_price", "amount")


def _field(f: dict | None) -> dict | None:
    if not isinstance(f, dict):
        return None
    return {"status": f.get("status"), "value": f.get("value"), "evidence": f.get("evidence") or []}


def evidence(payload: dict) -> dict:
    """What the payload rests on: each header field and line as the order reads (the effective view), with its
    source evidence, and every reviewer decision recorded on the revision."""
    view = effective_view(payload)
    return {
        "header": {name: _field(view.get("header", {}).get(name)) for name in _HEADER},
        "lines": [{"line_ref": f"L{line_id}", "line": line_id, **{name: _field(line.get(name)) for name in _LINE}}
                  for line_id, line in draft_lines(view)],
        "decisions": {"selections": payload.get("selections", []), "corrections": payload.get("corrections", []),
                      "acceptances": payload.get("acceptances", []),
                      **({"line_edits": payload["line_edits"]} if payload.get("line_edits") else {})},
    }


def preview(database_url: str, case_id: str, scope: str) -> dict | None:
    """The approval preview: one REPEATABLE READ snapshot, read only. None when the case is not in scope."""
    with connect(database_url) as conn:
        conn.isolation_level = IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        with conn.transaction():
            case = conn.execute("SELECT status FROM cases WHERE id = %s AND scope = %s",
                                (str(case_id), scope)).fetchone()
            if case is None:
                return None
            ready = approval_readiness(conn, str(case_id), lock=False)
            head = current(conn, str(case_id))
            report = None if head is None else _latest_report(conn, head["id"])
            payload = sha = None
            problems = []
            if head is None or report is None:
                problems = ["no validated revision yet"]
            else:
                inputs = _inputs(conn, str(case_id), scope, head, report)
                try:
                    built = build_business(inputs, reuse_external_ref=_prior_external_ref(conn, inputs.identity))
                    payload, sha = built.payload, built.sha256
                except NotBuildable as err:
                    problems = [f"{err.code}: {p}" for p in err.problems]
            active = _active(conn, str(case_id))
            existing = None if active is None else _result(conn, active["id"], active["intent_id"], "approved",
                                                           replayed=False)
    out = {"case_status": case["status"], "readiness": ready.to_json(), "payload": payload, "payload_sha256": sha,
           "unbuildable": problems or None, "revision": None, "report": None, "evidence": None, "warnings": [],
           "approval": existing}
    if head is not None:
        out["revision"] = {"number": head["number"], "payload_sha256": head["payload_sha256"].strip()}
        out["evidence"] = evidence(head["payload"])
    if report is not None:
        limit = int(reference(head["rule_versions"]["reference"]).profile.model_extra["freshness"]
                    ["max_reference_age_seconds"])
        observed = report["facts_observed_at"]
        out["report"] = {"id": report["id"], "report_sha256": report["report_sha256"].strip(),
                         "ruleset_version": report["ruleset_version"], "complete": report["complete"],
                         "approvable": report["approvable"], "validated_at": report["validated_at"].isoformat(),
                         "facts_source": (report["facts"] or {}).get("source"),
                         "facts_observed_at": None if observed is None else observed.isoformat(),
                         "facts_expire_at": None if observed is None else (observed + timedelta(seconds=limit))
                         .isoformat(), "freshness_limit_seconds": limit}
        out["warnings"] = report["report"].get("warnings", [])
    return out
