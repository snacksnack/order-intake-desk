"""Pause and resume submission dispatch (RC1-772, ADR 0030; PRD NF-07, AT-31) against real Postgres, S3 and the
sandbox ERP.

The promise under test is "no new authorization once the pause has committed": no attempt row is written and the
destination receives nothing new. A request authorized before the pause may still reach the ERP; the tests that let
one through say so, and say that they prove the request was allowed, not when its bytes travelled.

Every "one order" and "no order" is read from the destination's own tables. Each test leaves its scope resumed and its
parked jobs closed (the `undisturbed` fixture), because later tests in this worker share the database.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import json
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import dispatch_control as dc
from harbor import retry_policy as policy
from harbor import submit_worker
from harbor.api.app import create_app
from harbor.db import connect
from harbor.submit_worker import Env, utc_now
from harbor.worker import next_due_seconds, work_one
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_approval import approver_settings, case, client  # noqa: F401
from tests.integration.test_corrections import order, text_for
from tests.integration.test_sandbox_erp import API, admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (  # noqa: F401
    EARLY,
    LOSE,
    NOT_FOUND,
    Paused,
    Scripted,
    admin_client,
    due,
    exactly_one_order,
    go,
    job,
    resume,
    until_settled,
    wait_seconds,
)
from tests.integration.test_submit_worker import (  # noqa: F401
    REPO,
    _kill,
    _tamper_command,
    approve,
    destination,
    erp,
    expire_lease,
    fault,
    fresh_dataset,
    intent_of,
    lookups,
    state,
)
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import response

LATER = Env(clock=lambda: utc_now() + timedelta(seconds=policy.WINDOW_SECONDS + 60))


# --- helpers ---------------------------------------------------------------------------------------------------------

def _clear(settings) -> None:
    """Resume every paused scope and close every parked job, so nothing leaks into the next test."""
    with connect(settings.database_url) as conn:
        heads = conn.execute("SELECT DISTINCT ON (scope) scope, action FROM dispatch_control_events "
                             "ORDER BY scope, seq DESC").fetchall()
        conn.execute("UPDATE jobs SET state = 'done' WHERE state = 'held' AND hold_reason = %s", (dc.PARKED,))
        conn.commit()
    for h in heads:
        if h["action"] == "pause":
            dc.control(settings.database_url, "resume", scope=h["scope"], actor="dev:local", reason="test cleanup",
                       client_request_id=f"cleanup-{uuid.uuid4()}")


@pytest.fixture(autouse=True)
def undisturbed(settings):
    _clear(settings)
    yield
    _clear(settings)


def app_for(settings, store, *roles, scope=None):
    s = dataclasses.replace(settings, dev_roles=tuple(roles), scope=scope or settings.scope)
    return TestClient(create_app(s, store), headers=SAME_ORIGIN)


@pytest.fixture
def own(settings, store):
    """An administrator in a scope of its own, so event counts here are this test's alone."""
    scope = f"own-{uuid.uuid4().hex[:8]}"
    return app_for(settings, store, "administrator", scope=scope), scope


def pause(c, reason="ERP maintenance window", request_id=None):
    return c.post("/api/admin/dispatch/pause", json={"reason": reason, "client_request_id": request_id or rid()})


def unpause(c, reason="ERP maintenance over", request_id=None):
    return c.post("/api/admin/dispatch/resume", json={"reason": reason, "client_request_id": request_id or rid()})


def rid() -> str:
    return f"dc-{uuid.uuid4()}"


def new_case(client, settings, store) -> str:
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    return case_id


def park_again(settings, erp, admin_client) -> None:
    """One flap: dispatch is running, a worker claims the job, and a pause commits before it authorizes. A parked job
    is not claimed while paused, so each park is a separate claim that the pause caught (then dispatch resumes)."""
    worker = Paused(settings, erp, "claimed")
    assert pause(admin_client).status_code == 201
    assert worker.release().detail["reason"] == dc.PARKED
    assert unpause(admin_client).status_code == 201


def holds(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM dispatch_pause_holds WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


def events(settings, scope) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM dispatch_control_events WHERE scope = %s ORDER BY seq",
                            (scope,)).fetchall()


def submit_job(settings, case_id) -> dict:
    return job(settings, case_id)


def force(settings, sql, *args) -> None:
    """Test-only writes to the mutable jobs row, to stand in for time passing or a crash."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(sql, args)


# --- the boundary: a claimed worker, a race, a request already in flight ---------------------------------------------

def test_a_claimed_worker_paused_immediately_before_dispatch_authorizes_and_sends_nothing(client, admin_client,
                                                                                         settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    worker = Paused(settings, erp, "claimed")             # claimed: lease and fencing token taken, nothing authorized
    assert pause(admin_client).status_code == 201
    result = worker.release()
    assert result.action == "held" and result.detail["reason"] == dc.PARKED
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"], s["job"]["hold_reason"]) == (
        "approved", "pending", "held", dc.PARKED)            # the case is not put on hold; the job is parked
    assert s["attempts"] == [] and erp.sent == []
    assert destination(sandbox, intent["external_ref"])["received"] == []
    [h] = holds(settings, case)
    assert (h["disposition"], h["intent_status"]) == ("parked", "pending")
    assert go(settings, erp) is None                         # not claimable while paused

    assert unpause(admin_client).status_code == 201
    assert go(settings, erp).action == "submitted"
    exactly_one_order(sandbox, intent, posts=1)


def test_a_pause_racing_an_authorization_that_holds_the_lock_waits_and_the_authorization_wins(
        client, admin_client, settings, sandbox, erp, case):
    """The worker holds the shared control lock and has read "not paused". The pause cannot commit until that
    authorization commits, so the attempt was authorized before the pause took effect."""
    intent = approve(client, settings, case, erp)
    worker = Paused(settings, erp, "authorizing")
    out = []
    t = threading.Thread(target=lambda: out.append(dc.control(
        settings.database_url, "pause", scope=settings.scope, actor="dev:local", reason="race: pause second",
        client_request_id=rid())))
    t.start()
    t.join(1.0)
    assert t.is_alive()                                       # waiting for the authorization's commit
    result = worker.release()
    t.join(30)
    assert out[0][0] == 201
    assert result.action == "submitted"
    [attempt] = state(settings, case)["attempts"]
    event = events(settings, settings.scope)[-1]
    assert event["action"] == "pause"
    assert attempt["started_at"] < event["created_at"]
    exactly_one_order(sandbox, intent, posts=1)


def test_a_pause_racing_an_authorization_commits_first_and_the_loser_leaves_no_attempt_row(
        client, admin_client, settings, sandbox, erp, case):
    """The pause holds the exclusive lock, uncommitted. The worker, holding job, intent, case and identity, waits on
    the shared lock, then reads the committed pause and authorizes nothing."""
    intent = approve(client, settings, case, erp)
    reached, gate, out, points, results = threading.Event(), threading.Event(), [], [], []

    def pause_hook(p):
        if p == "locked":
            reached.set()
            assert gate.wait(60)

    p = threading.Thread(target=lambda: out.append(dc.control(
        settings.database_url, "pause", scope=settings.scope, actor="dev:local", reason="race: pause first",
        client_request_id=rid(), hook=pause_hook)))
    p.start()
    assert reached.wait(30)
    w = threading.Thread(target=lambda: results.append(go(settings, erp, points.append)))
    w.start()
    w.join(1.0)
    assert w.is_alive() and "claimed" in points               # blocked on the control lock, after its claim
    gate.set()
    p.join(30)
    w.join(30)
    assert out[0][0] == 201
    assert results[0].action == "held" and results[0].detail["reason"] == dc.PARKED
    assert "authorizing" not in points and "started" not in points
    s = state(settings, case)
    assert s["attempts"] == [] and erp.sent == []
    assert destination(sandbox, intent["external_ref"])["received"] == []


def test_at31_pause_while_an_earlier_request_is_in_flight(client, admin_client, settings, sandbox, http, case):
    """AT-31. A request authorized before the pause (its attempt row committed) still reaches the ERP after the pause
    commits: that is allowed, and this test proves only that it is allowed, not when its bytes travelled. Its answer is
    lost, so the outcome is uncertain. While paused: no new send, and the uncertain work stays reconcilable by lookup.
    After resume, the same key and bytes, within the same window and budgets."""
    erp = Scripted(sandbox, sends=[LOSE], lookups=[NOT_FOUND])   # committed, answer lost; first lookup misses
    intent = approve(client, settings, case, erp)
    in_flight = Paused(settings, erp, "started")                  # authorized, not yet sent
    assert pause(admin_client).status_code == 201                 # the pause does not wait for it
    first = in_flight.release()
    assert first.action == "retry_scheduled"                      # UNKNOWN: the request reached the ERP after pause
    assert len(destination(sandbox, intent["external_ref"])["received"]) == 1

    due(settings, case)
    second = go(settings, erp)
    assert second.action == "retry_scheduled" and second.detail["reason"] == dc.LOOKUP_ONLY
    assert len(erp.looked) == 1 and erp.looked[0] != "FOUND" and len(erp.sent) == 1   # looked up; no new POST
    assert len(state(settings, case)["attempts"]) == 1

    assert unpause(admin_client).status_code == 201
    due(settings, case)
    third = go(settings, erp)                                     # the real lookup finds the committed order
    assert third.action == "submitted" and third.detail["confirmed_by"].startswith("lookup:")
    exactly_one_order(sandbox, intent, posts=1)


# --- reconciliation continues while paused ----------------------------------------------------------------------------

def test_a_later_lookup_finds_the_verified_order_while_paused_without_resuming_or_another_post(
        client, admin_client, settings, sandbox, http, case):
    erp = Scripted(sandbox, sends=[LOSE], lookups=[NOT_FOUND])
    intent = approve(client, settings, case, erp)
    assert go(settings, erp, env=EARLY).action == "retry_scheduled"    # committed at the ERP, answer lost
    assert pause(admin_client).status_code == 201

    due(settings, case)
    missed = go(settings, erp, env=EARLY)
    assert missed.action == "retry_scheduled" and missed.detail["reason"] == dc.LOOKUP_ONLY
    assert 4 <= wait_seconds(settings, case) <= 5.5                     # backoff, not a busy poll
    assert go(settings, erp) is None                                    # nothing claimable before then
    [h] = holds(settings, case)
    assert (h["disposition"], h["intent_status"]) == ("lookup_scheduled", "outcome_unknown")

    due(settings, case)
    found = go(settings, erp)
    assert found.action == "submitted" and found.detail["confirmed_by"].startswith("lookup:")
    assert len(erp.looked) == 2 and erp.looked[-1] == "FOUND"
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    assert len(s["attempts"]) == 1 and len(erp.sent) == 1
    assert events(settings, settings.scope)[-1]["action"] == "pause"   # never resumed
    exactly_one_order(sandbox, intent, posts=1)


def test_an_uncertain_lookup_that_would_post_holds_then_proceeds_after_resume_with_the_same_key_and_bytes(
        client, admin_client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)              # UNKNOWN; nothing was created
    assert go(settings, erp).action == "retry_scheduled"
    window = submit_job(settings, case)["window_started_at"]
    assert pause(admin_client).status_code == 201

    due(settings, case)
    held = go(settings, erp)
    assert held.action == "retry_scheduled" and held.detail["reason"] == dc.LOOKUP_ONLY
    assert len(state(settings, case)["attempts"]) == 1 and len(erp.sent) == 1

    assert unpause(admin_client).status_code == 201
    due(settings, case)
    assert go(settings, erp).action == "submitted"
    s = state(settings, case)
    assert [a["attempt_no"] for a in s["attempts"]] == [1, 2]
    assert {a["idempotency_key"] for a in s["attempts"]} == {intent["idempotency_key"]}
    assert {a["body_sha256"] for a in s["attempts"]} == {intent["command_sha256"].strip()}
    assert erp.sent[0] == erp.sent[1]                             # the same bytes under the same key
    j = submit_job(settings, case)
    assert j["window_started_at"] == window and j["resumes"] == 0   # no new window, no new budget
    assert {lk["window_started_at"] for lk in lookups(settings, case)} == {window}
    exactly_one_order(sandbox, intent, posts=2)


def test_paused_lookups_spend_the_existing_lookup_budget_and_then_exhaust_without_a_post(
        client, admin_client, settings, sandbox, http, case):
    erp = Scripted(sandbox, sends=[LOSE], lookups=[NOT_FOUND] * (policy.MAX_LOOKUPS + 2))
    intent = approve(client, settings, case, erp)
    assert go(settings, erp).action == "retry_scheduled"
    assert pause(admin_client).status_code == 201
    *_, last = until_settled(settings, case, erp)
    assert last.action == "exhausted" and last.detail["reason"] == policy.EXHAUSTED
    assert last.detail["remote_outcome"] == "unknown"
    assert len(lookups(settings, case)) == policy.MAX_LOOKUPS and len(erp.sent) == 1
    s = state(settings, case)
    assert (s["case"], s["job"]["state"]) == ("submission_hold", "exhausted")
    pause_id = events(settings, settings.scope)[-1]["id"]
    assert s["events"][-1][3]["dispatch_paused"] == pause_id
    assert [h["disposition"] for h in holds(settings, case)] == ["lookup_scheduled"] * (policy.MAX_LOOKUPS - 1) + [
        "exhausted"]
    assert len(destination(sandbox, intent["external_ref"])["received"]) == 1


# --- resume: scheduling restrictions and the window -------------------------------------------------------------------

def test_after_resume_a_parked_job_keeps_its_waits_and_no_other_hold_is_revived(client, admin_client, settings, store,
                                                                                sandbox, erp, http, case):
    approve(client, settings, case, erp)
    _tamper_command(settings, case)
    assert go(settings, erp).detail["reason"] == "COMMAND_HASH_MISMATCH"   # an unrelated hold
    other, case = case, new_case(client, settings, store)                    # the case under test

    intent = approve(client, settings, case, erp)
    admin(http, "/admin/faults", kind="temporary_429", external_ref=intent["external_ref"],
          params={"retry_after": 60}, times=1)
    assert go(settings, erp, env=EARLY).detail["reason"] == "THROTTLED"
    assert pause(admin_client).status_code == 201
    due(settings, case)
    parked = go(settings, erp)                         # every attempt proven not created: parked, not reconciled
    assert parked.action == "held" and parked.detail["reason"] == dc.PARKED
    assert submit_job(settings, case)["remote_not_before"] > utc_now()

    assert unpause(admin_client).status_code == 201
    assert go(settings, erp) is None                   # the destination's wait still applies
    force(settings, "UPDATE jobs SET remote_not_before = now() - interval '1 second', "
                        "not_before = now() + interval '1 hour' WHERE case_id = %s AND kind = 'submit'", case)
    assert go(settings, erp) is None                   # so does a not_before
    force(settings, "UPDATE jobs SET not_before = NULL, remote_wait_unresolved = true "
                        "WHERE case_id = %s AND kind = 'submit'", case)
    assert go(settings, erp) is None                   # and an unresolved wait
    force(settings, "UPDATE jobs SET remote_wait_unresolved = false WHERE case_id = %s AND kind = 'submit'", case)
    assert go(settings, erp).action == "submitted"
    s = state(settings, other)
    assert (s["job"]["state"], s["job"]["hold_reason"]) == ("held", "COMMAND_HASH_MISMATCH")
    exactly_one_order(sandbox, intent, posts=2)


def test_paused_time_counts_against_the_window_and_the_operator_sees_it(client, admin_client, settings, sandbox, erp,
                                                                       case):
    intent = approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    assert go(settings, erp).detail["reason"] == dc.PARKED
    read = admin_client.get("/api/admin/dispatch").json()
    assert read["paused"] and (read["parked_jobs"], read["parked_window_over"]) == (1, 0)
    force(settings, "UPDATE jobs SET window_started_at = window_started_at - interval '31 minutes' "
                        "WHERE case_id = %s AND kind = 'submit'", case)   # stands in for a 31-minute pause
    r = unpause(admin_client)
    assert r.status_code == 201 and r.json()["state"]["parked_window_over"] == 1
    exhausted = go(settings, erp)
    assert exhausted.action == "exhausted" and exhausted.detail["reason"] == policy.EXHAUSTED
    s = state(settings, case)
    assert (s["case"], s["intent"], s["attempts"]) == ("submission_hold", "pending", [])
    assert resume(admin_client, intent).status_code == 201       # the per-intent resume opens a new window
    assert go(settings, erp).action == "submitted"
    exactly_one_order(sandbox, intent, posts=1)


def test_a_parked_job_is_resumed_only_by_resuming_dispatch(client, admin_client, settings, erp, case):
    intent = approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    assert go(settings, erp).detail["reason"] == dc.PARKED
    r = resume(admin_client, intent)
    assert r.status_code == 409 and r.json()["error"]["code"] == "DISPATCH_PAUSED"


# --- an idle worker's next wake (RC1-887, ADR 0052): it must match what is claimable --------------------------------

def test_an_idle_worker_wakes_for_a_scheduled_retry_and_a_parked_jobs_waits(client, admin_client, settings, erp, case):
    def due_in():
        return next_due_seconds(settings.database_url)

    def set_job(sql):
        force(settings, f"UPDATE jobs SET {sql} WHERE case_id = %s AND kind = 'submit'", case)

    approve(client, settings, case, erp)
    assert due_in() == 0                                # queued
    set_job("state = 'retry_scheduled', not_before = now() + interval '200 seconds'")
    assert 190 < due_in() <= 200
    set_job("state = 'queued', not_before = NULL")

    assert pause(admin_client).status_code == 201
    assert go(settings, erp).detail["reason"] == dc.PARKED
    assert due_in() is None                             # only the resume, a write that rings, can release it
    assert unpause(admin_client).status_code == 201
    set_job("not_before = now() + interval '100 seconds', remote_not_before = now() + interval '300 seconds'")
    assert 290 < due_in() <= 300                        # the later of its two waits
    set_job("remote_wait_unresolved = true")
    assert due_in() is None                             # not claimable until an operator settles it
    set_job("remote_wait_unresolved = false, remote_not_before = now(), not_before = NULL")
    assert go(settings, erp).action == "submitted"
    assert due_in() is None


# --- the lost-worker count: window- and claim-specific ----------------------------------------------------------------

def test_repeated_pause_and_resume_cycles_do_not_count_as_lost_workers(client, admin_client, settings, sandbox, erp,
                                                                       case):
    intent = approve(client, settings, case, erp)
    for _ in range(submit_worker.MAX_CLAIMS + 1):
        park_again(settings, erp, admin_client)
    assert submit_job(settings, case)["window_claims"] == submit_worker.MAX_CLAIMS + 1
    assert len(holds(settings, case)) == submit_worker.MAX_CLAIMS + 1
    # Each park is a completed hold of this window and claim, so none of them is a lost worker.
    assert go(settings, erp).action == "submitted"
    exactly_one_order(sandbox, intent, posts=1)


def test_a_crash_before_the_hold_commits_still_counts_as_a_lost_claim(client, admin_client, settings, sandbox, erp,
                                                                      case):
    intent = approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    for _ in range(submit_worker.MAX_CLAIMS):
        _kill(settings, sandbox, "withheld")          # SIGKILL inside the withholding transaction
        expire_lease(settings, case)
    assert holds(settings, case) == []                # nothing committed, so nothing is excused
    assert unpause(admin_client).status_code == 201
    result = go(settings, erp)
    assert result.detail["reason"] == "WORKER_LOST_BEFORE_DISPATCH"
    assert result.detail["claims"] == submit_worker.MAX_CLAIMS + 1
    assert state(settings, case)["attempts"] == [] and erp.sent == []
    assert destination(sandbox, intent["external_ref"])["received"] == []


def test_parks_from_an_earlier_window_do_not_excuse_claims_after_a_per_intent_resume(client, admin_client, settings,
                                                                                     erp, case):
    intent = approve(client, settings, case, erp)
    for _ in range(2):
        park_again(settings, erp, admin_client)
    assert go(settings, erp, env=LATER).action == "exhausted"      # the window ran out
    assert resume(admin_client, intent).status_code == 201         # a new window, budgets reset by the operator
    force(settings, "UPDATE jobs SET window_claims = %s WHERE case_id = %s AND kind = 'submit'",
              submit_worker.MAX_CLAIMS, case)                      # three claims of the new window were lost
    result = go(settings, erp)
    assert result.detail["reason"] == "WORKER_LOST_BEFORE_DISPATCH"   # the two old parks excuse none of them
    assert erp.sent == []


# --- persistence, roles, scope ----------------------------------------------------------------------------------------

def test_a_pause_survives_a_new_process(client, admin_client, settings, store, sandbox, erp, case):
    approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    cfg = {"database_url": settings.database_url, "sandbox": sandbox.__dict__, "kill_at": "never"}
    out = subprocess.run([sys.executable, "-m", "tests.integration.submit_child", json.dumps(cfg)], cwd=REPO,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"action": "held"}
    assert app_for(settings, store, "viewer").get("/api/admin/dispatch").json()["paused"] is True
    assert state(settings, case)["attempts"] == [] and erp.sent == []


@pytest.mark.parametrize("role", ["viewer", "reviewer", "approver"])
def test_only_admin_operate_pauses_or_resumes(settings, store, role):
    scope = f"own-{uuid.uuid4().hex[:8]}"
    c = app_for(settings, store, role, scope=scope)
    assert pause(c).status_code == 403 and unpause(c).status_code == 403
    read = c.get("/api/admin/dispatch")                            # the state is readable with case.read
    assert read.status_code == 200 and (read.json()["scope"], read.json()["paused"]) == (scope, False)
    assert events(settings, scope) == []
    admin = app_for(settings, store, "administrator", scope=scope)
    assert pause(admin).status_code == 201 and unpause(admin).status_code == 201


def test_a_pause_in_another_scope_does_not_stop_this_one(client, settings, store, sandbox, erp, case):
    other_scope = f"other-{uuid.uuid4().hex[:8]}"
    other = app_for(settings, store, "administrator", scope=other_scope)
    assert pause(other).status_code == 201
    assert other.get("/api/admin/dispatch").json()["paused"] is True
    here = app_for(settings, store, "viewer")
    read = here.get("/api/admin/dispatch").json()
    assert (read["scope"], read["paused"]) == (settings.scope, False)
    intent = approve(client, settings, case, erp)
    assert go(settings, erp).action == "submitted"
    exactly_one_order(sandbox, intent, posts=1)
    assert unpause(here).status_code == 403                       # and nobody here can resume it


# --- requests: reasons, idempotency, double pause ---------------------------------------------------------------------

def test_a_reason_and_a_request_id_are_required(own, settings):
    c, scope = own
    assert pause(c, reason="  ").json()["error"]["code"] == "REASON_REQUIRED"
    assert pause(c, reason="x" * 501).status_code == 422
    assert pause(c, request_id="short").json()["error"]["code"] == "INVALID_REQUEST"
    assert events(settings, scope) == []


def test_double_pause_and_double_resume_are_refused_and_write_nothing(own, settings):
    c, scope = own
    assert unpause(c).json()["error"]["code"] == "NOT_PAUSED"
    first = pause(c)
    assert first.status_code == 201 and first.json()["state"]["paused"] is True
    again = pause(c)
    assert again.status_code == 409 and again.json()["error"]["code"] == "ALREADY_PAUSED"
    assert again.json()["error"]["current"]["id"] == first.json()["event"]["id"]
    assert unpause(c).status_code == 201
    assert unpause(c).json()["error"]["code"] == "NOT_PAUSED"
    assert [e["action"] for e in events(settings, scope)] == ["pause", "resume"]


def test_an_exact_retry_returns_the_original_event_even_after_the_state_changed(own, settings):
    c, scope = own
    request_id = rid()
    first = pause(c, reason="ERP cut-over", request_id=request_id)
    assert first.status_code == 201
    assert unpause(c).status_code == 201
    again = pause(c, reason="  ERP cut-over ", request_id=request_id)   # the same request, trimmed
    assert again.status_code == 200 and again.json()["outcome"] == "replayed"
    assert again.json()["event"] == first.json()["event"]
    assert again.json()["state"]["paused"] is False                    # the current state, reported as it is
    assert len(events(settings, scope)) == 2


def test_a_request_id_reused_for_another_request_is_refused(own, settings, store):
    c, scope = own
    request_id = rid()
    assert pause(c, reason="ERP cut-over", request_id=request_id).status_code == 201
    for r in (pause(c, reason="another reason", request_id=request_id),                     # reason
              unpause(c, reason="ERP cut-over", request_id=request_id),                     # action
              pause(app_for(settings, store, "administrator", scope=f"other-{uuid.uuid4().hex[:8]}"),
                    reason="ERP cut-over", request_id=request_id)):                          # scope
        assert r.status_code == 409 and r.json()["error"]["code"] == "REQUEST_ID_REUSED"
    assert len(events(settings, scope)) == 1


def test_concurrent_requests_record_one_pause(own, settings):
    c, scope = own
    same = rid()
    with ThreadPoolExecutor(8) as pool:
        replays = list(pool.map(lambda _: pause(c, reason="same request", request_id=same), range(8)))
    assert sorted(r.status_code for r in replays) == [200] * 7 + [201]
    assert unpause(c).status_code == 201
    with ThreadPoolExecutor(8) as pool:
        firsts = list(pool.map(lambda i: pause(c, reason=f"operator {i}"), range(8)))
    assert sorted(r.status_code for r in firsts) == [201] + [409] * 7
    assert {r.json()["error"]["code"] for r in firsts if r.status_code == 409} == {"ALREADY_PAUSED"}
    assert [e["action"] for e in events(settings, scope)] == ["pause", "resume", "pause"]


# --- the chain, as the database enforces it ---------------------------------------------------------------------------

INSERT = ("INSERT INTO dispatch_control_events (scope, seq, action, follows, follows_seq, actor, client_request_id, "
          "reason) VALUES (%s, %s, %s, %s, %s, 'dev:local', %s, 'chain test') RETURNING id")


def _insert(conn, scope, seq, action, follows=None, follows_seq=None):
    return conn.execute(INSERT, (scope, seq, action, follows, follows_seq, rid())).fetchone()[0]


def test_concurrent_first_pauses_make_one_root(settings):
    scope = f"chain-{uuid.uuid4().hex[:8]}"
    a = psycopg.connect(settings.database_url)
    _insert(a, scope, 1, "pause")                                   # uncommitted root
    errors = []

    def second():
        with psycopg.connect(settings.database_url) as b:
            try:
                _insert(b, scope, 1, "pause")
            except psycopg.errors.UniqueViolation as e:
                errors.append(e)

    t = threading.Thread(target=second)
    t.start()
    t.join(0.5)
    assert t.is_alive()                                             # waits on the first root's unique key
    a.commit()
    a.close()
    t.join(30)
    assert len(errors) == 1 and len(events(settings, scope)) == 1


def test_the_chain_refuses_stale_foreign_gapped_or_repeated_links(settings):
    scope, elsewhere = f"chain-{uuid.uuid4().hex[:8]}", f"chain-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        root = _insert(conn, scope, 1, "pause")
        foreign = _insert(conn, elsewhere, 1, "pause")
        head = _insert(conn, scope, 2, "resume", root, 1)
        refused = [
            (psycopg.errors.UniqueViolation, (scope, 1, "pause", None, None)),         # a second root
            (psycopg.errors.UniqueViolation, (scope, 2, "resume", root, 1)),           # stale predecessor
            (psycopg.errors.ForeignKeyViolation, (scope, 3, "pause", foreign, 2)),     # another scope's event
            (psycopg.errors.ForeignKeyViolation, (scope, 3, "pause", root, 2)),        # not the event at seq - 1
            (psycopg.errors.CheckViolation, (scope, 4, "resume", head, 2)),            # a gap
            (psycopg.errors.CheckViolation, (scope, 3, "resume", head, 2)),            # not alternating
            (psycopg.errors.CheckViolation, (scope, 1, "pause", root, 0)),             # a root with a predecessor
        ]
        for error, args in refused:
            with pytest.raises(error):
                _insert(conn, *args)
        _insert(conn, scope, 3, "pause", head, 2)                                       # extending the head
    assert [e["action"] for e in events(settings, scope)] == ["pause", "resume", "pause"]


def test_pause_rows_refuse_update_and_delete(admin_client, client, settings, erp, case):
    approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    assert go(settings, erp).detail["reason"] == dc.PARKED
    for sql in ("UPDATE dispatch_control_events SET reason = 'rewritten'", "DELETE FROM dispatch_control_events",
                "UPDATE dispatch_pause_holds SET disposition = 'parked'", "DELETE FROM dispatch_pause_holds"):
        with psycopg.connect(settings.database_url) as conn, \
                pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)


def test_a_hold_must_name_a_pause_and_its_own_job(admin_client, client, settings, erp, case):
    approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    assert go(settings, erp).detail["reason"] == dc.PARKED
    assert unpause(admin_client).status_code == 201
    [h] = holds(settings, case)
    resumed = events(settings, settings.scope)[-1]["id"]
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO dispatch_pause_holds (job_id, fencing_token, window_started_at, intent_id, case_id, "
                     "scope, pause_event_id, disposition, intent_status) VALUES (%s, %s, %s, %s, %s, %s, %s, "
                     "'parked', 'pending')", (h["job_id"], h["fencing_token"] + 100, h["window_started_at"],
                                              h["intent_id"], h["case_id"], h["scope"], resumed))


# --- the timeline -----------------------------------------------------------------------------------------------------

def test_pause_and_resume_appear_on_the_timeline_of_a_case_they_held(client, admin_client, settings, store, erp, case):
    approve(client, settings, case, erp)
    bystander = new_case(client, settings, store)
    paused = pause(admin_client, reason="ERP maintenance window")
    assert go(settings, erp).detail["reason"] == dc.PARKED
    resumed = unpause(admin_client, reason="ERP maintenance over")
    assert go(settings, erp).action == "submitted"

    entries = client.get(f"/api/cases/{case}/timeline").json()["entries"]
    by_kind = {e["kind"]: e for e in entries}
    p, h, r = by_kind["dispatch.paused"], by_kind["submission.dispatch_withheld"], by_kind["dispatch.resumed"]
    assert (p["actor"], p["reason"], p["request_id"]) == ("dev:local", "ERP maintenance window",
                                                           paused.headers["X-Request-Id"])
    assert (r["actor"], r["reason"], r["request_id"]) == ("dev:local", "ERP maintenance over",
                                                           resumed.headers["X-Request-Id"])
    assert r["refs"]["follows"] == p["refs"]["event_id"] == h["refs"]["pause_event_id"]
    assert h["detail"]["disposition"] == "parked" and h["actor"] == "service:submit"
    kinds = [e["kind"] for e in entries]
    assert kinds.index("dispatch.paused") < kinds.index("submission.dispatch_withheld") < kinds.index(
        "dispatch.resumed") < kinds.index("submission.dispatch_authorized")
    other = [e["kind"] for e in client.get(f"/api/cases/{bystander}/timeline").json()["entries"]]
    assert not {"dispatch.paused", "dispatch.resumed", "submission.dispatch_withheld"} & set(other)


# --- the lock claim: pause and resume take no job, intent or case lock ------------------------------------------------

def test_pause_and_resume_take_no_job_intent_or_case_lock(client, settings, erp, case):
    """A narrow claim, tested as such: while another transaction holds this case's job, intent and case rows, pause
    and resume complete (under a lock timeout) and the pausing backend holds no lock on those tables. That is what
    keeps them out of the authorizer's job -> intent -> case -> identity -> control order."""
    approve(client, settings, case, erp)
    with psycopg.connect(settings.database_url) as holder:
        holder.execute("SELECT 1 FROM jobs WHERE case_id = %s AND kind = 'submit' FOR UPDATE", (case,))
        holder.execute("SELECT 1 FROM submission_intents WHERE case_id = %s FOR UPDATE", (case,))
        holder.execute("SELECT 1 FROM cases WHERE id = %s FOR UPDATE", (case,))
        seen = []

        def look(point):
            if point == "locked":
                with psycopg.connect(settings.database_url) as probe:
                    seen.extend(probe.execute(
                        "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE l.pid IN "
                        "(SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND mode = 'ExclusiveLock' "
                        " AND classid = %s AND granted) AND c.relname IN ('jobs', 'submission_intents', 'cases')",
                        (dc.LOCK_NAMESPACE,)).fetchall())
                    seen.append(("probed",))

        bounded = settings.database_url + "?options=-c%20lock_timeout%3D2000"   # waiting on a row lock would fail
        for action in ("pause", "resume"):
            status, _ = dc.control(bounded, action, scope=settings.scope, actor="dev:local",
                                   reason="lock test", client_request_id=rid(), hook=look)
            assert status == 201
        holder.rollback()
    assert seen == [("probed",), ("probed",)]
