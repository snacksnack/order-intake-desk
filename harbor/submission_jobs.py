"""Submit jobs on the shared queue (ADR 0004, ADR 0019): claim and fence only.

Approval commits a `submit` job with its intent. RC1-748's worker claims it here and sends the intent's stored
command under its stored idempotency key, never a rebuilt one. The extraction and validation claims filter by kind, so
a queued submit job waits untouched until this claim runs.
"""

from dataclasses import dataclass
from datetime import datetime

import psycopg

LEASE_SECONDS = 120


@dataclass(frozen=True)
class SubmitClaim:
    job_id: int
    case_id: str
    intent_id: str
    token: int
    claims: int
    command: dict
    command_sha256: str
    idempotency_key: str
    window_started_at: datetime | None = None   # the budget window this claim belongs to (RC1-749)
    window_claims: int = 0                       # claims in this window, this one included


class StaleClaim(Exception):
    """This worker's lease was taken over; it must not write a result."""


def claim(conn: psycopg.Connection, lease_seconds: float = LEASE_SECONDS) -> SubmitClaim | None:
    """Claim the oldest claimable submit job, with a new fencing token, and read its stored command. Claimable: queued,
    running with an expired lease, or retry_scheduled and due (RC1-749). The first claim of a budget window opens it."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE jobs SET state = 'running', attempts = attempts + 1, window_claims = window_claims + 1, "
            "window_started_at = COALESCE(window_started_at, now()), fencing_token = fencing_token + 1, "
            "lease_until = now() + make_interval(secs => %s), not_before = NULL, updated_at = now() "
            "WHERE id = (SELECT id FROM jobs WHERE kind = 'submit' AND (state = 'queued' "
            "            OR (state = 'running' AND lease_until < now()) "
            "            OR (state = 'retry_scheduled' AND not_before <= now())) "
            "            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) "
            "RETURNING id, case_id, intent_id, fencing_token, attempts, window_started_at, window_claims",
            (lease_seconds,)).fetchone()
        if row is None:
            return None
        intent = conn.execute("SELECT command, command_sha256, idempotency_key FROM submission_intents WHERE id = %s",
                              (row["intent_id"],)).fetchone()
    return SubmitClaim(row["id"], str(row["case_id"]), str(row["intent_id"]), row["fencing_token"], row["attempts"],
                       intent["command"], intent["command_sha256"].strip(), intent["idempotency_key"],
                       row["window_started_at"], row["window_claims"])


def fence(conn: psycopg.Connection, c: SubmitClaim) -> None:
    """Inside a transaction: lock the job and confirm this claim still owns it."""
    row = conn.execute("SELECT 1 FROM jobs WHERE id = %s AND fencing_token = %s AND state = 'running' FOR UPDATE",
                       (c.job_id, c.token)).fetchone()
    if row is None:
        raise StaleClaim(f"job {c.job_id} token {c.token}")
