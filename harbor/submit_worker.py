"""The submission worker (PRD SU-01..09 in part; RC1-748, ADR 0020): one bounded dispatch per claim.

For a claimed `submit` job (harbor.submission_jobs.claim):

1. **Attempt start**, one transaction: fence the claim, lock the intent, check it is `pending`, check the stored
   command's canonical bytes hash to the stored command hash, insert the attempt, move the intent to `dispatching`
   and the case `approved -> submitting`. Committed before any byte is sent. A pre-dispatch refusal (hash mismatch,
   too many claims without an attempt) leaves the intent `pending`, holds the job and moves the case to
   `submission_hold`, recording that no call was sent.
2. **Dispatch**, outside any transaction: the stored command's canonical bytes, under the stored key. Never rebuilt.
3. **Outcome**, one transaction: fence again, record the outcome row, then move intent, case and job by class.
   If the claim was taken over meanwhile, that transaction rolls back and the outcome is written by itself as
   evidence (`applied = false`), bound to the original attempt and token; nothing else changes.

A reclaimed job whose intent is past `pending` is never dispatched again here: the case goes to `outcome_unknown`
and the job is held for reconciliation, which is RC1-749's (lookup, retry with the same key, backoff, reopening).

No model is on this path: this module imports nothing from harbor.extraction, harbor.worker or the model SDK
(tests/test_boundary.py).

Lock order, everywhere: job row, then intent row, then case row (migration 0010).
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from harbor.erp import CreateOutcome, ErpAdapter, ReceiptCheck, canonical_bytes, stable_code, verify_receipt
from harbor.hashing import sha256_bytes
from harbor.states import transition
from harbor.submission_jobs import StaleClaim, SubmitClaim, claim, fence

log = logging.getLogger("harbor.submit_worker")

SERVICE_ACTOR = "service:submit"
MAX_CLAIMS = 3                 # claims that never reached an attempt start before the job is held
CREATE_TIMEOUT_SECONDS = 10.0  # one bounded call; a timeout is UNKNOWN, never a failure

Hook = Callable[[str], None]


@dataclass(frozen=True)
class Attempt:
    id: int
    number: int
    body: bytes
    key: str


@dataclass
class Result:
    """How one claim ended, for logs and tests."""
    action: str                  # submitted | rejected | outcome_unknown | held | retry_scheduled | stale
    detail: dict = field(default_factory=dict)


def _noop(_: str) -> None:
    pass


# --- persistence helpers ---------------------------------------------------------------------------------------------

def _lock_intent(conn: psycopg.Connection, intent_id: str) -> dict:
    return conn.execute("SELECT id, case_id, status, dataset, idempotency_key, command, command_sha256 "
                        "FROM submission_intents WHERE id = %s FOR UPDATE", (intent_id,)).fetchone()


def _set_intent(conn: psycopg.Connection, intent_id: str, status: str, proof: dict | None = None) -> None:
    conn.execute("UPDATE submission_intents SET status = %s, no_create_proof = COALESCE(%s, no_create_proof), "
                 "updated_at = now() WHERE id = %s", (status, Jsonb(proof) if proof else None, intent_id))


def _set_job(conn: psycopg.Connection, job_id: int, state: str, reason: str | None,
             retry_after: float | None = None) -> None:
    conn.execute("UPDATE jobs SET state = %s, hold_reason = %s, lease_until = NULL, updated_at = now(), "
                 "not_before = CASE WHEN %s::float8 IS NULL THEN NULL "
                 "                  ELSE now() + make_interval(secs => %s::float8) END WHERE id = %s",
                 (state, reason, retry_after, retry_after, job_id))


def _outcome_row(outcome: CreateOutcome, check: ReceiptCheck) -> dict:
    """The protected evidence: the full response (or its raw text) and the full receipt problems, values included."""
    body = outcome.body if isinstance(outcome.body, dict) else None
    order_id = body["order_id"] if outcome.kind == "CREATED" else None   # classify validated its shape
    return {"classification": outcome.kind, "http_status": outcome.status, "replayed": outcome.replayed,
            "retry_after": outcome.retry_after, "detail": outcome.detail, "response": body,
            "response_raw": outcome.raw, "receipt_problems": check.problems,
            "verified": outcome.kind == "CREATED" and check.ok, "order_id": order_id}


_COMPARED = ("classification", "http_status", "replayed", "detail", "response", "response_raw", "receipt_problems",
             "verified", "order_id")


def record_outcome(conn: psycopg.Connection, attempt_id: int, token: int, row: dict, *, applied: bool) -> bool:
    """Write the outcome of one attempt. Idempotent: writing the same outcome again changes nothing and returns
    False; a different outcome for the same attempt is refused (evidence is never overwritten)."""
    inserted = conn.execute(
        "INSERT INTO submission_attempt_outcomes (attempt_id, fencing_token, classification, http_status, replayed, "
        "retry_after, detail, response, response_raw, receipt_problems, verified, order_id, applied) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (attempt_id) DO NOTHING RETURNING 1",
        (attempt_id, token, row["classification"], row["http_status"], row["replayed"], row["retry_after"],
         row["detail"], Jsonb(row["response"]) if row["response"] is not None else None, row["response_raw"],
         Jsonb(row["receipt_problems"]), row["verified"], row["order_id"], applied)).fetchone()
    if inserted:
        return True
    have = conn.execute("SELECT * FROM submission_attempt_outcomes WHERE attempt_id = %s", (attempt_id,)).fetchone()
    if have["fencing_token"] != token or any(have[k] != row[k] for k in _COMPARED):
        raise RuntimeError(f"attempt {attempt_id} already has a different outcome; evidence is never overwritten")
    return False


# --- 1. attempt start ------------------------------------------------------------------------------------------------

def _hold_before_dispatch(conn, c: SubmitClaim, reason: str, detail: dict) -> Result:
    """Refused before any call. The intent stays pending (no attempt, nothing sent), the job is held, and the case
    leaves `approved` for `submission_hold` so nothing treats it as queued."""
    ref = {"job_id": c.job_id, "intent_id": c.intent_id, "dispatched": False, **detail}
    transition(conn, c.case_id, "submission_hold", actor=SERVICE_ACTOR, reason=reason, ref=ref,
               expect_from=("approved",))
    _set_job(conn, c.job_id, "held", reason)
    log.warning("submit job %s: %s before dispatch; no call was sent", c.job_id, reason)
    return Result("held", {"reason": reason, "dispatched": False, **detail})


def _after_reclaim(conn, c: SubmitClaim, intent: dict) -> Result:
    """The intent is past pending: an earlier claim may have sent the command. Never send it again here."""
    last = conn.execute(
        "SELECT a.id, a.attempt_no, o.classification, o.applied FROM submission_attempts a "
        "LEFT JOIN submission_attempt_outcomes o ON o.attempt_id = a.id WHERE a.intent_id = %s "
        "ORDER BY a.attempt_no DESC LIMIT 1", (c.intent_id,)).fetchone()
    detail = {"intent_status": intent["status"], "attempt_id": last and last["id"],
              "late_outcome": last and last["classification"]}
    if intent["status"] in ("dispatching", "outcome_unknown"):
        reason = "WORKER_LOST_AFTER_DISPATCH"
        if intent["status"] == "dispatching":
            _set_intent(conn, c.intent_id, "outcome_unknown")
        case = conn.execute("SELECT status FROM cases WHERE id = %s", (c.case_id,)).fetchone()["status"]
        if case == "submitting":   # a case already held or unknown keeps its state and its recorded reason
            transition(conn, c.case_id, "outcome_unknown", actor=SERVICE_ACTOR, reason=reason,
                       ref={"job_id": c.job_id, "intent_id": c.intent_id, **detail}, expect_from=("submitting",))
    else:   # confirmed or rejected_no_create while the job still ran: leave every state alone and say so
        reason = f"INTENT_ALREADY_{intent['status'].upper()}"
    _set_job(conn, c.job_id, "held", reason)
    log.warning("submit job %s: reclaimed with intent %s; not dispatched again (%s)", c.job_id, intent["status"],
                reason)
    return Result("held" if reason.startswith("INTENT_") else "outcome_unknown", {"reason": reason, **detail})


def start(conn: psycopg.Connection, c: SubmitClaim) -> Attempt | Result:
    """Authorize one dispatch and commit that before sending, or end the claim without sending."""
    with conn.transaction():
        fence(conn, c)
        intent = _lock_intent(conn, c.intent_id)
        if intent["status"] != "pending":
            return _after_reclaim(conn, c, intent)
        if c.claims > MAX_CLAIMS:
            return _hold_before_dispatch(conn, c, "WORKER_LOST_BEFORE_DISPATCH", {"claims": c.claims})
        body = canonical_bytes(intent["command"])
        body_sha = sha256_bytes(body)
        if body_sha != intent["command_sha256"].strip():
            return _hold_before_dispatch(conn, c, "COMMAND_HASH_MISMATCH",
                                         {"stored_sha256": intent["command_sha256"].strip(),
                                          "bytes_sha256": body_sha})
        number = conn.execute("SELECT count(*) + 1 AS n FROM submission_attempts WHERE intent_id = %s",
                              (c.intent_id,)).fetchone()["n"]
        attempt_id = conn.execute(
            "INSERT INTO submission_attempts (intent_id, attempt_no, job_id, fencing_token, idempotency_key, "
            "command_sha256, body_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (c.intent_id, number, c.job_id, c.token, intent["idempotency_key"], intent["command_sha256"].strip(),
             body_sha)).fetchone()["id"]
        _set_intent(conn, c.intent_id, "dispatching")
        transition(conn, c.case_id, "submitting", actor=SERVICE_ACTOR, reason="submission dispatch authorized",
                   ref={"job_id": c.job_id, "intent_id": c.intent_id, "attempt_id": attempt_id},
                   expect_from=("approved",))
    return Attempt(attempt_id, number, body, intent["idempotency_key"])


# --- 2. dispatch -----------------------------------------------------------------------------------------------------

def dispatch(adapter: ErpAdapter, command: dict, command_sha256: str, dataset: str, body: bytes,
             key: str) -> tuple[CreateOutcome, ReceiptCheck]:
    """Send the bytes and check a CREATED receipt against the stored command, hash and dataset. Pure apart from the
    one HTTP call, so the measurement uses exactly this function."""
    outcome = adapter.send_order(body, key)
    if outcome.kind != "CREATED":
        return outcome, ReceiptCheck()
    return outcome, verify_receipt(command, outcome.body, expected_sha256=command_sha256, expected_dataset=dataset)


# --- 3. outcome ------------------------------------------------------------------------------------------------------

def _apply(conn, c: SubmitClaim, attempt: Attempt, outcome: CreateOutcome, check: ReceiptCheck) -> Result:
    """Case events, job reasons, results and logs carry identifiers, classifications and stable codes only. What the
    destination actually said stays in the outcome row (and, for a rejection, the intent's proof)."""
    ref = {"job_id": c.job_id, "intent_id": c.intent_id, "attempt_id": attempt.id,
           "classification": outcome.kind, "http_status": outcome.status}
    kind = outcome.kind

    def case_to(status: str, reason: str, **extra) -> None:
        transition(conn, c.case_id, status, actor=SERVICE_ACTOR, reason=reason, ref={**ref, **extra},
                   expect_from=("submitting",))

    if kind == "CREATED" and check.ok:
        order_id = outcome.body["order_id"]
        _set_intent(conn, c.intent_id, "confirmed")
        case_to("submitted", "destination receipt verified", order_id=order_id, replayed=outcome.replayed)
        _set_job(conn, c.job_id, "done", None)
        return Result("submitted", {"order_id": order_id})
    if kind == "CREATED":   # AT-27: an order exists, but not provably the approved one
        _set_intent(conn, c.intent_id, "outcome_unknown")
        case_to("submission_hold", "RECEIPT_MISMATCH", order_id=outcome.body["order_id"], codes=check.codes)
        _set_job(conn, c.job_id, "held", "RECEIPT_MISMATCH")
        log.error("ALERT receipt mismatch: case %s attempt %s: %s", c.case_id, attempt.id, ",".join(check.codes))
        return Result("held", {"reason": "RECEIPT_MISMATCH", "codes": check.codes})
    if kind == "REJECTED":  # AT-25: the destination guarantees no order and no reservation
        body = outcome.body
        proof = {"classification": "REJECTED", "no_order_created": True, "no_stock_reserved": True,
                 "attempt_id": attempt.id, "http_status": outcome.status, "replayed": outcome.replayed,
                 "reasons": body.get("reasons") if isinstance(body.get("reasons"), list) else []}
        _set_intent(conn, c.intent_id, "rejected_no_create", proof)
        codes = [(stable_code(r.get("code")) if isinstance(r, dict) else None) or "UNRECOGNIZED"
                 for r in proof["reasons"]]
        case_to("submission_rejected", "destination rejected the order with a no-create guarantee", reasons=codes)
        _set_job(conn, c.job_id, "done", None)
        return Result("rejected", {"reasons": codes})
    if kind in ("CONFLICT", "INVALID"):
        # Nothing was created by this request, but that is not a no-create proof for the logical order (an order
        # may exist under another key), so the intent keeps its reservation.
        reason = f"{kind}:{outcome.detail or 'unspecified'}"
        _set_intent(conn, c.intent_id, "outcome_unknown")
        case_to("submission_hold", reason, detail=outcome.detail)
        _set_job(conn, c.job_id, "held", reason)
        log.warning("submit job %s: %s; held", c.job_id, reason)
        return Result("held", {"reason": reason})
    if kind == "THROTTLED":
        # Proven not created by this request. The intent stays dispatching (an attempt was made) and the case stays
        # submitting: nothing says the remote outcome is unknown. RC1-749 retries after not_before with the same key.
        _set_job(conn, c.job_id, "retry_scheduled", "THROTTLED", outcome.retry_after)
        return Result("retry_scheduled", {"retry_after": outcome.retry_after, "detail": outcome.detail})
    # UNKNOWN: timeout, transport loss, 5xx, malformed response. Reconciliation is RC1-749's.
    _set_intent(conn, c.intent_id, "outcome_unknown")
    case_to("outcome_unknown", "OUTCOME_UNKNOWN", detail=outcome.detail)
    _set_job(conn, c.job_id, "held", "OUTCOME_UNKNOWN")
    return Result("outcome_unknown", {"detail": outcome.detail})


def finish(conn: psycopg.Connection, c: SubmitClaim, attempt: Attempt, outcome: CreateOutcome,
           check: ReceiptCheck) -> Result:
    row = _outcome_row(outcome, check)
    try:
        with conn.transaction():
            fence(conn, c)
            intent = _lock_intent(conn, c.intent_id)
            if intent["status"] != "dispatching":
                raise StaleClaim(f"intent {c.intent_id} is {intent['status']}")
            record_outcome(conn, attempt.id, c.token, row, applied=True)
            return _apply(conn, c, attempt, outcome, check)
    except StaleClaim:
        # The fenced transaction rolled back. Keep what the destination said, bound to this attempt and token.
        with conn.transaction():
            record_outcome(conn, attempt.id, c.token, row, applied=False)
        log.warning("submit job %s: claim taken over; outcome %s of attempt %s kept as evidence only", c.job_id,
                    outcome.kind, attempt.id)
        return Result("stale", {"classification": outcome.kind, "attempt_id": attempt.id})


# --- the loop step ---------------------------------------------------------------------------------------------------

def process(conn: psycopg.Connection, adapter: ErpAdapter, c: SubmitClaim, hook: Hook = _noop) -> Result:
    hook("claimed")
    started = start(conn, c)
    if isinstance(started, Result):
        return started
    hook("started")
    intent = conn.execute("SELECT command, command_sha256, dataset FROM submission_intents WHERE id = %s",
                          (c.intent_id,)).fetchone()
    outcome, check = dispatch(adapter, intent["command"], intent["command_sha256"].strip(), intent["dataset"],
                                 started.body, started.key)
    hook("sent")
    result = finish(conn, c, started, outcome, check)
    log.info("submit job %s attempt %s: %s %s", c.job_id, started.id, result.action, json.dumps(result.detail,
                                                                                                 default=str))
    return result


def work_one(conn: psycopg.Connection, adapter: ErpAdapter, hook: Hook = _noop) -> Result | None:
    """Claim and process one submit job on an autocommit connection. None when none is queued."""
    c = claim(conn)
    if c is None:
        return None
    return process(conn, adapter, c, hook)
