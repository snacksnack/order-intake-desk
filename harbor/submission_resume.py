"""Manual resume of a held or exhausted submission (PRD SU-08, NF-07, 13.1; RC1-749, ADR 0021).

`POST /api/submissions/{intent_id}/resume {reason, client_request_id}`, capability `submission.resume`
(administrators only). It continues the same intent: the same job, key and stored bytes; it never builds a payload,
never mints a key and never chooses the case's next state (the evidence does).

- **Once per hold.** A resume is recorded against the job's fencing token while it is held (`UNIQUE (job_id,
  held_token)`), under the job row lock. A second resume of the same hold, concurrent or later, by anyone, gets the
  first one back (`already_resumed`) and resets nothing. The same request id replays its result; reused for another
  intent, it is refused.
- **Only holds a resume can help.** Budget exhaustion, a destination wait that outran the window, crashes before
  dispatch, and the holds 0010 left for reconciliation. Never a hash mismatch, a receipt mismatch or conflict, or a
  destination conflict or invalid request: the same key would get the same answer, and an operator cannot fix them
  by retrying. Never a job parked by a dispatch pause (RC1-772): only resuming dispatch releases it.
- **Never before the destination's wait.** The job's `remote_not_before` (Retry-After, its actual deadline) survives
  the resume; the job is not claimable before it. A wait the destination asked for that no timestamp can hold, or
  whose length 0010 did not record (`remote_wait_unresolved`), is refused outright (`REMOTE_WAIT_UNRESOLVED`): an
  ordinary resume cannot bypass it.
- **The case moves only where its intent's evidence allows** (the database checks it too): intent pending ->
  `approved`; every attempt proven not created -> `submitting`; anything else -> `outcome_unknown`, so the first
  claim reconciles before any POST.
- The new budget window opens at the first claim after the resume.

Lock order: job row, then intent row, then case row.
"""

import psycopg

from harbor.db import connect
from harbor.dispatch_control import PARKED
from harbor.states import transition
from harbor.submit_worker import remote_outcome

RESUMABLE = frozenset({"SUBMISSION_BUDGET_EXHAUSTED", "THROTTLE_EXCEEDS_WINDOW", "WORKER_LOST_BEFORE_DISPATCH",
                       "OUTCOME_UNKNOWN", "WORKER_LOST_AFTER_DISPATCH"})


class SubmissionResumeRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


def _result(conn: psycopg.Connection, resume_id: int, outcome: str) -> dict:
    r = conn.execute("SELECT * FROM submission_resumes WHERE id = %s", (resume_id,)).fetchone()
    job = conn.execute("SELECT id, state, not_before, remote_not_before FROM jobs WHERE id = %s",
                       (r["job_id"],)).fetchone()
    intent = conn.execute("SELECT status, case_id FROM submission_intents WHERE id = %s",
                          (r["intent_id"],)).fetchone()
    case = conn.execute("SELECT status FROM cases WHERE id = %s", (intent["case_id"],)).fetchone()
    return {"outcome": outcome, "resume": {"id": r["id"], "intent_id": str(r["intent_id"]), "actor": r["actor"],
                                           "hold_reason": r["hold_reason"], "case_from": r["case_from"],
                                           "case_to": r["case_to"], "not_before": r["not_before"].isoformat(),
                                           "created_at": r["created_at"].isoformat()},
            "intent_status": intent["status"], "case_status": case["status"],
            "job": {"id": job["id"], "state": job["state"]}}


def _target(conn: psycopg.Connection, intent: dict) -> str:
    if intent["status"] == "pending":
        return "approved"
    if intent["status"] == "dispatching" and remote_outcome(conn, str(intent["id"])) == "not_created":
        return "submitting"
    return "outcome_unknown"


def resume(database_url: str, intent_id: str, *, scope: str, actor: str, reason: str,
           client_request_id: str) -> tuple[int, dict]:
    if not 8 <= len(client_request_id) <= 200:
        raise SubmissionResumeRefused(422, "INVALID_REQUEST", "client_request_id must be 8-200 characters.")
    if not 3 <= len(reason.strip()) <= 500:
        raise SubmissionResumeRefused(422, "REASON_REQUIRED", "Say why the submission may resume (3-500 characters).")
    with connect(database_url) as conn, conn.transaction():
        intent = conn.execute("SELECT id, case_id FROM submission_intents WHERE id = %s AND scope = %s",
                              (intent_id, scope)).fetchone()
        if intent is None:
            raise SubmissionResumeRefused(404, "NOT_FOUND", "No such submission.")
        prior = conn.execute("SELECT id, intent_id FROM submission_resumes WHERE actor = %s AND client_request_id = %s",
                             (actor, client_request_id)).fetchone()
        if prior is not None:
            if str(prior["intent_id"]) != str(intent_id):
                raise SubmissionResumeRefused(409, "REQUEST_ID_REUSED",
                                              "This request id was already used for another request.")
            return 200, _result(conn, prior["id"], "replayed")
        job = conn.execute("SELECT * FROM jobs WHERE intent_id = %s AND kind = 'submit' FOR UPDATE",
                           (intent_id,)).fetchone()
        intent = conn.execute("SELECT * FROM submission_intents WHERE id = %s FOR UPDATE", (intent_id,)).fetchone()
        if job["state"] not in ("held", "exhausted"):
            first = conn.execute("SELECT id FROM submission_resumes WHERE job_id = %s AND held_token = %s",
                                 (job["id"], job["fencing_token"])).fetchone()
            if first is not None and job["state"] in ("queued", "retry_scheduled"):
                return 200, _result(conn, first["id"], "already_resumed")
            raise SubmissionResumeRefused(409, "NOT_HELD", "This submission is not held.", {"job_state": job["state"]})
        if job["hold_reason"] == PARKED:
            raise SubmissionResumeRefused(409, "DISPATCH_PAUSED",
                                          "This submission is parked by a dispatch pause; it continues when dispatch "
                                          "resumes.", {"hold_reason": job["hold_reason"]})
        if job["hold_reason"] not in RESUMABLE:
            raise SubmissionResumeRefused(409, "NOT_RESUMABLE",
                                          "Resuming would repeat an answer that a retry cannot change.",
                                          {"hold_reason": job["hold_reason"]})
        if intent["status"] in ("confirmed", "rejected_no_create"):
            raise SubmissionResumeRefused(409, "NOT_RESUMABLE", "This submission is already decided.",
                                {"intent_status": intent["status"]})
        if job["remote_wait_unresolved"]:
            raise SubmissionResumeRefused(409, "REMOTE_WAIT_UNRESOLVED",
                                          "The destination asked for a wait whose end is not known; a resume cannot "
                                          "bypass it.", {"hold_reason": job["hold_reason"]})
        case_from = conn.execute("SELECT status FROM cases WHERE id = %s", (intent["case_id"],)).fetchone()["status"]
        case_to = _target(conn, intent) if case_from == "submission_hold" else case_from
        not_before = conn.execute("SELECT GREATEST(now(), %s::timestamptz) AS t",
                                  (job["remote_not_before"],)).fetchone()["t"]
        resume_id = conn.execute(
            "INSERT INTO submission_resumes (intent_id, job_id, held_token, actor, client_request_id, reason, "
            "hold_reason, case_from, case_to, not_before) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING id", (intent_id, job["id"], job["fencing_token"], actor, client_request_id, reason.strip(),
                             job["hold_reason"], case_from, case_to, not_before)).fetchone()["id"]
        conn.execute("UPDATE jobs SET state = 'retry_scheduled', hold_reason = NULL, not_before = %s, "
                     "lease_until = NULL, window_started_at = NULL, window_claims = 0, resumes = resumes + 1, "
                     "updated_at = now() WHERE id = %s", (not_before, job["id"]))
        if case_to != case_from:
            transition(conn, intent["case_id"], case_to, actor=actor, reason="submission resumed",
                       ref={"resume_id": resume_id, "job_id": job["id"], "intent_id": str(intent_id),
                            "hold_reason": job["hold_reason"]}, expect_from=("submission_hold",))
        return 201, _result(conn, resume_id, "resumed")
