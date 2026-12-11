"""Pause and resume submission dispatch (PRD NF-07, AT-31; RC1-772, ADR 0030).

**The boundary.** Once a pause has committed, no new POST is authorized in its scope, same-key retries included. The
check sits in the transaction that authorizes a dispatch (`submit_worker._start_attempt`, the only writer of
`submission_attempts`). A request authorized before the pause committed may still reach the ERP afterward: the promise
is no new authorization, not no network send.

**Serialization.** Authorizing a dispatch takes this scope's control lock in shared mode (`authorization_check`), last
in its lock order: job row, intent row, case row, identity key, control lock. Pause and resume take the same lock in
exclusive mode and no job, intent or case lock, so they add no edge to that order. An authorization holding the
shared lock commits its attempt before a pause can commit; one that asks for the lock after a pause committed reads
that pause (READ COMMITTED: each statement sees every earlier commit) and authorizes nothing.

**State.** The append-only `dispatch_control_events` chain is the only record; the latest event is the state. The
database keeps the chain linear and alternating (migration 0017).

**Requests.** A request id (`client_request_id`, per actor) names one request: its scope, action and trimmed reason. An
exact retry returns the original event, whatever the state is now; the same id with anything else is refused. A
second pause while paused, or a resume while not paused, is refused and writes nothing.

**What a pause does to submissions** (harbor.submit_worker): lookups and decisions from saved evidence continue within
the existing budgets. A claim that would POST is withheld: with no uncertain send the job is parked
(`held`/`DISPATCH_PAUSED`) until dispatch resumes; with an uncertain send it keeps reconciling by lookup only, on the
backoff schedule, until the order is found or the budget or window runs out. Resume writes one event and touches no
job: parked jobs become claimable again under their own scheduling restrictions. Paused time counts against the
30-minute window; nothing is reset.

This is an application-enforced audit log (RC1-778), not a record of every network send.
"""

from datetime import timedelta

import psycopg

from harbor import retry_policy as policy
from harbor.db import connect

LOCK_NAMESPACE = 7720001     # pg_advisory_xact_lock[_shared](LOCK_NAMESPACE, hashtext(scope))
PARKED = "DISPATCH_PAUSED"
LOOKUP_ONLY = "DISPATCH_PAUSED_LOOKUP_ONLY"
ACTIONS = ("pause", "resume")


class DispatchControlRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


def _noop(_: str) -> None:
    pass


def _head(conn: psycopg.Connection, scope: str) -> dict | None:
    return conn.execute("SELECT * FROM dispatch_control_events WHERE scope = %s ORDER BY seq DESC LIMIT 1",
                        (scope,)).fetchone()


def authorization_check(conn: psycopg.Connection, scope: str) -> int | None:
    """Inside the transaction that would authorize a dispatch, holding job, intent, case and identity: take the
    scope's control lock in shared mode (held to commit) and return the id of the pause in force, or None."""
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s, hashtext(%s))", (LOCK_NAMESPACE, scope))
    head = _head(conn, scope)
    return head["id"] if head is not None and head["action"] == "pause" else None


# --- reads -----------------------------------------------------------------------------------------------------------

def _event(e: dict | None) -> dict | None:
    if e is None:
        return None
    return {"id": e["id"], "seq": e["seq"], "action": e["action"], "actor": e["actor"], "reason": e["reason"],
            "request_id": e["request_id"], "created_at": e["created_at"].isoformat()}


def _summary(conn: psycopg.Connection, scope: str) -> dict:
    head = _head(conn, scope)
    paused = head is not None and head["action"] == "pause"
    window = timedelta(seconds=policy.WINDOW_SECONDS)
    jobs = conn.execute(
        "SELECT count(*) FILTER (WHERE j.state = 'held' AND j.hold_reason = %(parked)s) AS parked, "
        "  count(*) FILTER (WHERE j.state = 'held' AND j.hold_reason = %(parked)s "
        "                   AND j.window_started_at + %(window)s < now()) AS parked_window_over, "
        "  count(*) FILTER (WHERE j.state = 'retry_scheduled' AND j.hold_reason = %(lookup)s) AS reconciling "
        "FROM jobs j JOIN cases c ON c.id = j.case_id WHERE j.kind = 'submit' AND c.scope = %(scope)s",
        {"parked": PARKED, "lookup": LOOKUP_ONLY, "window": window, "scope": scope}).fetchone()
    return {"scope": scope, "paused": paused, "current": _event(head),
            # Parked jobs whose 30-minute window has passed exhaust at their first claim after resume and then
            # need a per-intent resume (paused time counts against the window).
            "parked_jobs": jobs["parked"], "parked_window_over": jobs["parked_window_over"],
            "reconciling_jobs": jobs["reconciling"]}


def state(database_url: str, *, scope: str) -> dict:
    with connect(database_url) as conn:
        return _summary(conn, scope)


# --- pause and resume ------------------------------------------------------------------------------------------------

def _prior(conn: psycopg.Connection, actor: str, client_request_id: str) -> dict | None:
    return conn.execute("SELECT * FROM dispatch_control_events WHERE actor = %s AND client_request_id = %s",
                        (actor, client_request_id)).fetchone()


def _replay(conn, prior: dict, scope: str, action: str, reason: str) -> tuple[int, dict]:
    if (prior["scope"], prior["action"], prior["reason"]) != (scope, action, reason):
        raise DispatchControlRefused(409, "REQUEST_ID_REUSED",
                                     "This request id was already used for another request.")
    return 200, {"outcome": "replayed", "event": _event(prior), "state": _summary(conn, scope)}


def control(database_url: str, action: str, *, scope: str, actor: str, reason: str, client_request_id: str,
            request_id: str | None = None, hook=_noop) -> tuple[int, dict]:
    """Pause or resume dispatch in `scope`. 201 recorded; 200 exact replay; 409/422 refusals write nothing."""
    if action not in ACTIONS:
        raise ValueError(action)
    if not 8 <= len(client_request_id) <= 200:
        raise DispatchControlRefused(422, "INVALID_REQUEST", "client_request_id must be 8-200 characters.")
    reason = reason.strip()
    if not 3 <= len(reason) <= 500:
        raise DispatchControlRefused(422, "REASON_REQUIRED", f"Say why dispatch should {action} (3-500 characters).")
    with connect(database_url) as conn:
        try:
            with conn.transaction():
                # The exclusive lock first: a concurrent request with the same id is then seen committed below.
                conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (LOCK_NAMESPACE, scope))
                prior = _prior(conn, actor, client_request_id)
                if prior is not None:
                    return _replay(conn, prior, scope, action, reason)
                head = _head(conn, scope)
                paused = head is not None and head["action"] == "pause"
                if action == "pause" and paused:
                    raise DispatchControlRefused(409, "ALREADY_PAUSED", "Dispatch is already paused.",
                                                 {"current": _event(head)})
                if action == "resume" and not paused:
                    raise DispatchControlRefused(409, "NOT_PAUSED", "Dispatch is not paused.",
                                                 {"current": _event(head)})
                event = conn.execute(
                    "INSERT INTO dispatch_control_events (scope, seq, action, follows, follows_seq, actor, "
                    "client_request_id, reason, request_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                    (scope, 1 if head is None else head["seq"] + 1, action, None if head is None else head["id"],
                     None if head is None else head["seq"], actor, client_request_id, reason,
                     request_id)).fetchone()
                hook("locked")      # test seam: holding the exclusive lock, before commit
        except psycopg.errors.UniqueViolation:
            # The same request id committed in another scope's lock meanwhile: replay it or refuse.
            prior = _prior(conn, actor, client_request_id)
            if prior is None:
                raise
            return _replay(conn, prior, scope, action, reason)
        return 201, {"outcome": "paused" if action == "pause" else "resumed", "event": _event(event),
                     "state": _summary(conn, scope)}
