"""The lookup-only verification job for a submission conflict (RC1-777, ADR 0028 section 6).

A `conflict_verify` job belongs to one verification episode (harbor.conflict_resolution). Each claim makes at most one
lookup by external reference, never a POST: there is no path from here to `submit_worker._start_attempt`, the only
writer of submission_attempts. The lookup is authorized (a submission_lookups row naming this job, its fencing token
and window) and committed before the request, so a worker killed after sending it still spent it.

Budget, per episode: at most MAX_LOOKUPS authorized lookups, within one 30-minute window from the job's first claim.
Pauses, lease takeovers, other actors and new request ids reset nothing. Between misses the backoff grows (5 s up to
300 s). A destination wait recorded on the intent's submit job (Retry-After) is honored, never shortened; an
unresolved one stops verification. The window closing ends the episode: only a person opens another (renew).

Every answer is evidence, recorded holding the intent row, whether or not this claim still owns the job. An answer
that adds a contradiction (a receipt that does not verify, or a verified receipt of a different order) is recorded as
a new conflict through the submit worker's own path. A verified receipt of the same order is proof: the job stops,
and a person may then resolve.

Lock order: job row, intent row, case row, identity key, as everywhere else.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

import psycopg

from harbor import retry_policy as policy
from harbor import submit_worker as sw
from harbor.conflict_resolution import EXHAUSTED, KIND, MAX_LOOKUPS, contradicts, identity_of, open_conflicts
from harbor.erp import ErpAdapter, LookupOutcome, ReceiptCheck
from harbor.submission_jobs import LEASE_SECONDS, StaleClaim, fence

log = logging.getLogger("harbor.conflict_verify")

SERVICE_ACTOR = "service:verify"
PROOF_FOUND = "PROOF_FOUND"
CLOSED = "CONFLICTS_CLOSED"
REMOTE_WAIT_UNRESOLVED = "REMOTE_WAIT_UNRESOLVED"
SCHEDULED = "VERIFY_LOOKUP"


@dataclass(frozen=True)
class VerifyClaim:
    job_id: int
    case_id: str
    intent_id: str
    episode_id: int
    token: int
    window_started_at: datetime


def claim(conn: psycopg.Connection, lease_seconds: float = LEASE_SECONDS) -> VerifyClaim | None:
    """The oldest claimable verification job, with a new fencing token. The window opens at its first claim."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE jobs SET state = 'running', attempts = attempts + 1, window_claims = window_claims + 1, "
            "window_started_at = COALESCE(window_started_at, now()), fencing_token = fencing_token + 1, "
            "lease_until = now() + make_interval(secs => %s), not_before = NULL, updated_at = now() "
            "WHERE id = (SELECT id FROM jobs WHERE kind = %s AND (state = 'queued' "
            "            OR (state = 'running' AND lease_until < now()) "
            "            OR (state = 'retry_scheduled' AND not_before <= now())) "
            "            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) "
            "RETURNING id, case_id, intent_id, episode_id, fencing_token, window_started_at",
            (lease_seconds, KIND)).fetchone()
    if row is None:
        return None
    return VerifyClaim(row["id"], str(row["case_id"]), str(row["intent_id"]), row["episode_id"],
                       row["fencing_token"], row["window_started_at"])


def _used(conn: psycopg.Connection, c: VerifyClaim) -> int:
    return conn.execute("SELECT count(*) AS n FROM submission_lookups WHERE job_id = %s",
                        (c.job_id,)).fetchone()["n"]


def _stop(conn: psycopg.Connection, c: VerifyClaim, state: str, reason: str, **detail) -> sw.Result:
    sw._set_job(conn, c.job_id, state, reason)
    log.warning("verify job %s (episode %s): %s %s", c.job_id, c.episode_id, state, reason)
    return sw.Result(state, {"reason": reason, **detail})


def _next(conn: psycopg.Connection, c: VerifyClaim, env: sw.Env, remote_not_before: datetime | None) -> sw.Result:
    n = _used(conn, c)
    plan = policy.next_lookup_only(now=env.clock(), window_started_at=c.window_started_at, lookups=n,
                                   draw=env.draw(), remote_not_before=remote_not_before)
    if plan.exhaust:
        return _stop(conn, c, "exhausted", EXHAUSTED, lookups=n)
    sw._set_job(conn, c.job_id, "retry_scheduled", SCHEDULED, not_before=plan.at)
    return sw.Result("retry_scheduled", {"reason": SCHEDULED, "not_before": plan.at.isoformat(), "lookups": n})


def begin(conn: psycopg.Connection, c: VerifyClaim, env: sw.Env = sw.DEFAULT_ENV) -> sw.LookupAuth | sw.Result:
    with conn.transaction():
        fence(conn, c)
        intent = sw._lock_intent(conn, c.intent_id)
        sw._lock_case_and_identity(conn, intent)
        closed = conn.execute("SELECT 1 FROM submission_conflict_resolutions WHERE episode_id = %s",
                              (c.episode_id,)).fetchone()
        if closed or not open_conflicts(conn, identity_of(intent)):
            return _stop(conn, c, "done", CLOSED)
        sub = conn.execute("SELECT remote_not_before, remote_wait_unresolved FROM jobs WHERE intent_id = %s "
                           "AND kind = 'submit'", (c.intent_id,)).fetchone()
        if sub is not None and sub["remote_wait_unresolved"]:
            return _stop(conn, c, "exhausted", REMOTE_WAIT_UNRESOLVED)
        now = env.clock()
        if policy.window_over(now, c.window_started_at) or _used(conn, c) >= MAX_LOOKUPS:
            return _stop(conn, c, "exhausted", EXHAUSTED, lookups=_used(conn, c))
        remote = None if sub is None else sub["remote_not_before"]
        if remote is not None and remote > now:
            return _next(conn, c, env, remote)
        return sw._authorize_lookup(conn, c, intent)


def _record(conn: psycopg.Connection, c: VerifyClaim, intent: dict, auth: sw.LookupAuth, lk: LookupOutcome,
            check: ReceiptCheck, *, applied: bool) -> bool:
    """Record the answer and any contradiction it adds. Returns whether it added one."""
    sw._record_lookup(conn, c, auth, lk, check, applied=applied)
    if not contradicts(conn, c.intent_id, auth.id):
        return False
    v = sw.verdict(conn, c.intent_id)
    if v.kind != "conflict":
        return False
    sw._record_conflict(conn, intent, v, f"lookup:{auth.id}", SERVICE_ACTOR)
    return True


def after_lookup(conn: psycopg.Connection, c: VerifyClaim, auth: sw.LookupAuth, lk: LookupOutcome,
                 check: ReceiptCheck, env: sw.Env = sw.DEFAULT_ENV, hook: sw.Hook = sw._noop) -> sw.Result:
    try:
        with conn.transaction():
            fence(conn, c)
            intent = sw._lock_intent(conn, c.intent_id)
            added = _record(conn, c, intent, auth, lk, check, applied=True)
            if lk.kind == "FOUND" and check.ok and not added:
                hook("proof_found")
                return _stop(conn, c, "done", PROOF_FOUND, lookup_id=auth.id)
            sub = conn.execute("SELECT remote_not_before FROM jobs WHERE intent_id = %s AND kind = 'submit'",
                               (c.intent_id,)).fetchone()
            return _next(conn, c, env, None if sub is None else sub["remote_not_before"])
    except StaleClaim:
        with conn.transaction():
            intent = sw._lock_intent(conn, c.intent_id)
            _record(conn, c, intent, auth, lk, check, applied=False)
        log.warning("verify job %s: claim taken over; lookup %s kept as evidence", c.job_id, auth.id)
        return sw.Result("stale", {"lookup_id": auth.id, "classification": lk.kind})


def process(conn: psycopg.Connection, adapter: ErpAdapter, c: VerifyClaim, hook: sw.Hook = sw._noop,
            env: sw.Env = sw.DEFAULT_ENV) -> sw.Result:
    hook("claimed")
    step = begin(conn, c, env)
    if isinstance(step, sw.Result):
        return step
    intent = conn.execute("SELECT command, command_sha256, dataset, external_ref FROM submission_intents "
                          "WHERE id = %s", (c.intent_id,)).fetchone()
    lk, check = sw.look_up(adapter, intent)
    hook("looked_up")
    return after_lookup(conn, c, step, lk, check, env, hook)


def work_one(conn: psycopg.Connection, adapter: ErpAdapter, hook: sw.Hook = sw._noop, env: sw.Env = sw.DEFAULT_ENV,
             lease_seconds: float = LEASE_SECONDS) -> sw.Result | None:
    """Claim and process one verification job on an autocommit connection. None when none is claimable."""
    c = claim(conn, lease_seconds)
    if c is None:
        return None
    return process(conn, adapter, c, hook, env)
