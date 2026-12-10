"""Reject an unsubmitted case and release its PO (PRD section 4, AP-05, section 11; RC1-764, ADR 0023).

`POST /api/cases/{id}/reject {revision, reason, client_request_id}`, capability `case.reject` (reviewers). Allowed from
`draft_ready` (naming the current revision), `technical_hold` and `needs_manual` (no revision: extraction never wrote
one). Refused, writing nothing, in every other state. `rejected` is terminal.

One transaction, in the shared lock order (job, intent, case, identity):

1. **Jobs.** The case's queued or held extract and validate jobs, `FOR UPDATE`, by id. A running job is left alone: a
   running validation may finish, and its report stays inert (no history, no approval). No intent row: a rejectable
   case has no open intent, and `rejected_no_create` intents are terminal and only read.
2. **Case.** The case row `FOR NO KEY UPDATE`, then every check. The set of eligible jobs is read again, without a lock:
   a job that became queued or held while this transaction waited (an extraction that finished into technical_hold,
   a revalidation that committed) was not locked in step 1, and locking it now would take a job lock after the case
   lock: `harbor.worker.resume` holds that job and waits for this case, a deadlock. So the transaction is rolled back
   and started again from step 1 instead, at most MAX_TRIES times. Holding the case row does not stop every job from
   becoming eligible: the validate worker holds an exhausted job (WORKER_LOST) under its job lock alone. The case
   trigger catches that at the transition (`cases_rejected_jobs_cancelled`), and that refusal is retried the same way.
3. **Identity.** The PO is released under the identity key (`harbor.identity.release`).
4. **Record.** The rejection row, then each cancelled job's state and rejection id together, then the case edge
   through `harbor.states.transition`, whose trigger checks all of the above (migration 0013).

Requests: an exact replay (same actor, request id and fingerprint) returns the original result; the same request id
with another fingerprint is REQUEST_ID_REUSED. Any other request on a rejected case is CASE_REJECTED: a rejection is
made once.
"""

from collections.abc import Callable

import psycopg
from psycopg.types.json import Jsonb

from harbor.db import connect
from harbor.hashing import sha256_json
from harbor.identity import release
from harbor.revisions import current, stale
from harbor.states import transition

FINGERPRINT_VERSION = "reject-1"
REJECTABLE = ("draft_ready", "technical_hold", "needs_manual")
PRE_DRAFT = ("technical_hold", "needs_manual")
FROZEN = ("approved", "submitting", "outcome_unknown", "submission_hold")
MAX_TRIES = 5
_ELIGIBLE = ("SELECT id FROM jobs WHERE case_id = %s AND kind IN ('extract', 'validate') "
             "AND state IN ('queued', 'held') ORDER BY id")

Hook = Callable[[str], None]


class RejectionRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


class _Contended(Exception):
    """A job became eligible after step 1: roll back and start again."""


def fingerprint(scope: str, case_id: str, revision: int | None, reason: str) -> str:
    return sha256_json([FINGERPRINT_VERSION, scope, str(case_id), revision, reason])


def _check_shape(*, actor: str, revision: object, reason: object, client_request_id: object) -> str:
    if not isinstance(client_request_id, str) or not 8 <= len(client_request_id) <= 200:
        raise RejectionRefused(400, "CLIENT_REQUEST_ID_REQUIRED", "client_request_id must be 8-200 characters.")
    text = reason.strip() if isinstance(reason, str) else ""
    if not 3 <= len(text) <= 500:
        raise RejectionRefused(422, "REASON_REQUIRED", "A rejection needs a reason (3-500 characters).")
    if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int)):
        raise RejectionRefused(422, "INVALID_REQUEST", "revision is a revision number or null.")
    if not (actor.startswith("okta:") and len(actor) > 5) and actor != "dev:local":
        raise RejectionRefused(403, "PERSON_REQUIRED", "Only a signed-in person can reject a case.")
    return text


def _result(conn: psycopg.Connection, rejection_id: int, replayed: bool) -> dict:
    r = conn.execute("SELECT r.*, v.number AS revision, cf.number AS carry_forward_revision FROM case_rejections r "
                     "LEFT JOIN revisions v ON v.id = r.revision_id "
                     "LEFT JOIN revisions cf ON cf.id = r.carry_forward_revision_id WHERE r.id = %s",
                     (rejection_id,)).fetchone()
    jobs = conn.execute("SELECT id, kind FROM jobs WHERE rejection_id = %s ORDER BY id", (rejection_id,)).fetchall()
    case = conn.execute("SELECT status FROM cases WHERE id = %s", (r["case_id"],)).fetchone()
    return {"outcome": "rejected", "replayed": replayed, "case_status": case["status"],
            "rejection": summary_of(r), "cancelled_jobs": [{"id": j["id"], "kind": j["kind"]} for j in jobs]}


def summary_of(r: dict) -> dict:
    """The case view's rejection block (also the API result)."""
    return {"id": r["id"], "case_id": str(r["case_id"]), "from_status": r["from_status"], "revision": r["revision"],
            "reason": r["reason"], "actor": r["actor"], "at": r["created_at"].isoformat(),
            "identity": r["identity"], "reopening_id": r["reopening_id"],
            "carry_forward_revision": r["carry_forward_revision"]}


def summary(conn: psycopg.Connection, case_id: str) -> dict | None:
    r = conn.execute("SELECT r.*, v.number AS revision, cf.number AS carry_forward_revision FROM case_rejections r "
                     "LEFT JOIN revisions v ON v.id = r.revision_id "
                     "LEFT JOIN revisions cf ON cf.id = r.carry_forward_revision_id WHERE r.case_id = %s",
                     (case_id,)).fetchone()
    return None if r is None else summary_of(r)


def _replay(conn: psycopg.Connection, actor: str, client_request_id: str, fp: str) -> dict | None:
    row = conn.execute("SELECT id, fingerprint FROM case_rejections WHERE actor = %s AND client_request_id = %s",
                       (actor, client_request_id)).fetchone()
    if row is None:
        return None
    if row["fingerprint"].strip() != fp:
        raise RejectionRefused(409, "REQUEST_ID_REUSED", "This client request id was already used for a different "
                                                         "request. Send a new id for a new request.")
    return _result(conn, row["id"], replayed=True)


def _refuse_state(conn: psycopg.Connection, case_id: str, status: str) -> None:
    if status == "rejected":
        existing = summary(conn, case_id)
        raise RejectionRefused(409, "CASE_REJECTED", "This case was already rejected.", {"rejection": existing})
    if status == "submission_rejected":
        blocked = conn.execute(
            "SELECT v.blocking_conflicts FROM approval_invalidations v JOIN submission_intents i ON i.id = v.intent_id "
            "WHERE i.case_id = %s ORDER BY i.created_at DESC LIMIT 1", (case_id,)).fetchone()
        raise RejectionRefused(409, "REOPEN_BLOCKED_BY_CONFLICT",
                               "The destination's answers about this PO disagree; this case waits for that conflict "
                               "to be resolved (RC1-750), not for a rejection.",
                               {"status": status, "conflicts": blocked["blocking_conflicts"] if blocked else []})
    if status not in REJECTABLE:
        why = ("its submission is in flight or unresolved" if status in FROZEN else
               "it was submitted" if status == "submitted" else
               "it repeats another case" if status == "linked_repeat" else
               "a decision on its link to another case closed it" if status == "linked_closed" else
               "extraction has not finished")
        raise RejectionRefused(409, "NOT_REJECTABLE", f"This case is {status}: it cannot be rejected because {why}.",
                               {"status": status})


def _reject_locked(conn: psycopg.Connection, case_id: str, *, scope: str, actor: str, revision: int | None,
                   reason: str, client_request_id: str, fp: str, request_id: str | None, hook: Hook) -> tuple:
    locked = [r["id"] for r in conn.execute(_ELIGIBLE + " FOR UPDATE", (case_id,)).fetchall()]
    hook("reject_jobs_locked")
    case = conn.execute("SELECT status FROM cases WHERE id = %s AND scope = %s FOR NO KEY UPDATE",
                        (case_id, scope)).fetchone()
    if case is None:
        raise RejectionRefused(404, "NOT_FOUND", "No such case.")
    hook("reject_case_locked")
    hit = _replay(conn, actor, client_request_id, fp)
    if hit is not None:
        return 200, hit
    status = case["status"]
    _refuse_state(conn, case_id, status)

    head = current(conn, case_id)
    if status == "draft_ready":
        if revision is None:
            raise RejectionRefused(422, "REVISION_REQUIRED", "Name the revision you are rejecting.")
        if head["number"] != revision:
            raise stale(conn, case_id, revision, head)
    elif revision is not None:
        raise RejectionRefused(422, "REVISION_NOT_EXPECTED", f"This case is {status}: extraction wrote no revision, "
                                                             "so the request names none.", {"status": status})
    if conn.execute("SELECT 1 FROM submission_intents WHERE case_id = %s AND status <> 'rejected_no_create'",
                    (case_id,)).fetchone() is not None:   # the database refuses it too
        raise RejectionRefused(409, "NOT_REJECTABLE", "This case has a submission that is not closed.",
                               {"status": status})

    # Step 2's re-read: a job that became eligible after step 1 is not ours to lock now (see the module docstring).
    eligible = [r["id"] for r in conn.execute(_ELIGIBLE, (case_id,)).fetchall()]
    if eligible != locked:
        raise _Contended()
    hook("reject_jobs_checked")

    released = release(conn, case_id, actor)
    reopening = conn.execute("SELECT id FROM case_reopenings WHERE case_id = %s ORDER BY id DESC LIMIT 1",
                             (case_id,)).fetchone()
    carried = None if reopening is None else conn.execute(
        "SELECT id FROM revisions WHERE reopening_id = %s", (reopening["id"],)).fetchone()
    rejection_id = conn.execute(
        "INSERT INTO case_rejections (case_id, scope, from_status, revision_id, reason, actor, client_request_id, "
        "fingerprint, request_id, identity, reopening_id, carry_forward_revision_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (case_id, scope, status, head["id"] if status == "draft_ready" else None, reason, actor, client_request_id,
         fp, request_id, Jsonb(released), reopening["id"] if reopening else None,
         carried["id"] if carried else None)).fetchone()["id"]
    if locked:
        conn.execute("UPDATE jobs SET state = 'cancelled', rejection_id = %s, lease_until = NULL, updated_at = now() "
                     "WHERE id = ANY(%s)", (rejection_id, locked))
    transition(conn, case_id, "rejected", actor=actor, reason=reason,
               ref={"rejection_id": rejection_id, "revision": head["number"] if status == "draft_ready" else None,
                    "cancelled_jobs": locked, "released_role": released["role_before"],
                    "promoted_case_id": released["promoted_case_id"],
                    "reopening_id": reopening["id"] if reopening else None},
               expect_from=(status,))
    return 201, rejection_id


def reject(database_url: str, case_id: str, *, scope: str, actor: str, revision: int | None, reason: object,
           client_request_id: object, request_id: str | None = None, hook: Hook | None = None) -> tuple[int, dict]:
    """Returns (HTTP status, body): 201 for a new rejection, 200 for an exact replay. Raises RejectionRefused or
    RevisionRefused (the RC1-746 STALE_REVISION body) and then writes nothing."""
    hook = hook or (lambda point: None)
    case_id = str(case_id)
    text = _check_shape(actor=actor, revision=revision, reason=reason, client_request_id=client_request_id)
    fp = fingerprint(scope, case_id, revision, text)
    with connect(database_url) as conn:
        if conn.execute("SELECT 1 FROM cases WHERE id = %s AND scope = %s", (case_id, scope)).fetchone() is None:
            raise RejectionRefused(404, "NOT_FOUND", "No such case.")
        hit = _replay(conn, actor, client_request_id, fp)
        if hit is not None:
            return 200, hit
    for _ in range(MAX_TRIES):
        try:
            with connect(database_url) as conn:
                with conn.transaction():
                    status, out = _reject_locked(conn, case_id, scope=scope, actor=actor, revision=revision,
                                                 reason=text, client_request_id=client_request_id, fp=fp,
                                                 request_id=request_id, hook=hook)
                    if status != 201:
                        return status, out
                    hook("reject_before_commit")
                return 201, _result(conn, out, replayed=False)
        except _Contended:
            hook("reject_retry")
        except psycopg.errors.CheckViolation as err:
            # A job became held after step 2's re-read by a writer that does not take the case lock (the validate
            # worker holds an exhausted job under its job lock alone). The trigger refused the transition; the
            # transaction has rolled back, and the retry locks that job at step 1.
            if err.diag.constraint_name != "cases_rejected_jobs_cancelled":
                raise
            hook("reject_retry")
        except psycopg.errors.UniqueViolation as err:
            if err.diag.constraint_name != "case_rejections_actor_client_request_id_key":
                raise
            # The same actor and request id won on another case (the case lock does not serialize two cases).
            with connect(database_url) as conn:
                hit = _replay(conn, actor, client_request_id, fp)
            if hit is not None:
                return 200, hit
            raise RejectionRefused(409, "REQUEST_ID_REUSED", "This client request id is in use by another "
                                                             "request.") from None
    raise RejectionRefused(409, "CONCURRENT_CHANGE", "The case's jobs kept changing while it was being rejected. "
                                                     "Reload it and try again.")
