"""Fencing old work across a dataset reset (RC1-774, ADR 0031; PRD IN-08, SU-09, AT-32) against real Postgres, S3 and
the sandbox ERP.

Every reset here is a Harbor reset that the real sandbox seeds by compare-and-set, ending with the new epoch open, so
the session database is left as the next test expects (xdist: each worker has its own databases). "No order" and "one
order" are read from the sandbox's own tables. The promise under test is no new POST authorization after a reset
commits; a request authorized before it may still reach the sandbox.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import threading
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import conflict_verify as cv
from harbor import datasets
from harbor.api.app import create_app
from harbor.db import connect
from harbor.timeline import collect
from harbor.worker import work_one
from tests.integration.conftest import SAME_ORIGIN, harbor_reset, open_dataset, sandbox_control
from tests.integration.test_approval import (  # noqa: F401
    approvable,
    approver_settings,
    body_from,
    case,
    client,
    preview,
)
from tests.integration.test_conflict_resolution import NoPost, held_conflict, resolve, run_verify, verify
from tests.integration.test_corrections import order, text_for, view
from tests.integration.test_dataset_reset import _holder_locks, fast_clock
from tests.integration.test_dispatch_pause import pause, unpause
from tests.integration.test_sandbox_erp import API, admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (  # noqa: F401
    LOSE,
    NOT_FOUND,
    Paused,
    Scripted,
    admin_client,
    due,
    exactly_one_order,
    fresh,
    go,
)
from tests.integration.test_submit_worker import (  # noqa: F401
    SandboxLive,
    approve,
    destination,
    erp,
    fresh_dataset,
    intent_of,
    lookups,
    state,
)
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import response

# --- helpers ---------------------------------------------------------------------------------------------------------

def rows(settings, sql, *args) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchall()


def fence_holds(settings, case_id) -> list[dict]:
    return rows(settings, "SELECT * FROM dataset_fence_holds WHERE case_id = %s ORDER BY id", case_id)


def epoch_of(settings, case_id) -> int:
    return rows(settings, "SELECT dataset_epoch FROM cases WHERE id = %s", case_id)[0]["dataset_epoch"]


class HeldReset:
    """A Harbor reset in a thread, holding the exclusive dataset lock at its hook until released."""

    def __init__(self, settings, sandbox):
        self.reached, self.gate, self.out = threading.Event(), threading.Event(), []
        control = sandbox_control(sandbox)

        def hook(point):
            if point == "locked":
                self.reached.set()
                assert self.gate.wait(60)

        def run():
            self.out.append(datasets.reset(settings.database_url, control, scope="harbor", owner_scope="harbor",
                                           actor="dev:local", reason="Fresh demo dataset", hook=hook,
                                           client_request_id=f"held-{uuid.uuid4()}"))

        self.thread = threading.Thread(target=run)
        self.thread.start()
        assert self.reached.wait(60)

    def release(self):
        self.gate.set()
        self.thread.join(60)
        status, out = self.out[0]
        assert status == 201, out
        return out["event"]


def wait_for_waiter(settings, timeout=20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if rows(settings, "SELECT count(*) AS n FROM pg_locks WHERE NOT granted AND pid IN "
                          "(SELECT pid FROM pg_stat_activity WHERE datname = current_database())")[0]["n"]:
            return
        time.sleep(0.02)
    raise AssertionError("nobody waited on a lock")


class Stops:
    """A submit worker in a thread that stops at each named hook point until that point is released."""

    def __init__(self, settings, adapter, *points):
        self.points = {p: (threading.Event(), threading.Event()) for p in points}
        self.results = []

        def hook(p):
            if p in self.points:
                self.points[p][0].set()
                assert self.points[p][1].wait(60)

        self.thread = threading.Thread(target=lambda: self.results.append(go(settings, adapter, hook)))
        self.thread.start()

    def at(self, point):
        assert self.points[point][0].wait(60)
        return self

    def release(self, point):
        self.points[point][1].set()

    def result(self):
        for _, gate in self.points.values():
            gate.set()
        self.thread.join(60)
        return self.results[0]


def busy_reset(settings, sandbox) -> str:
    with pytest.raises(datasets.DatasetRefused) as busy:
        datasets.reset(settings.database_url, sandbox_control(sandbox), scope="harbor", owner_scope="harbor",
                       actor="dev:local", reason="Fresh demo dataset", client_request_id=f"busy-{uuid.uuid4()}",
                       clock=fast_clock(), sleep=lambda _: None)
    return busy.value.code


def case_for(client, settings, store, po) -> str:
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    return case_id


# --- AT-32 -----------------------------------------------------------------------------------------------------------

def test_at32_a_delayed_old_job_never_writes_into_the_new_dataset(client, settings, sandbox, erp, case):
    """AT-32: an approved submission whose job is still queued when the dataset is reset. Its claim authorizes no POST:
    the job is held, the case leaves its open state, the destination receives nothing. The fresh dataset serves new
    work as usual, and the old case keeps its history."""
    intent = approve(client, settings, case, erp)
    old_dataset = intent["dataset"]
    new_dataset = harbor_reset(settings, sandbox)
    assert new_dataset != old_dataset and open_dataset() == new_dataset

    result = go(settings, erp)
    assert (result.action, result.detail["reason"]) == ("held", datasets.FENCED)
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["hold_reason"], s["attempts"]) == \
        ("submission_hold", "pending", datasets.FENCED, [])
    assert erp.sent == [] and destination(sandbox, intent["external_ref"])["received"] == []
    [hold] = fence_holds(settings, case)
    event = rows(settings, "SELECT * FROM dataset_events WHERE dataset = %s", new_dataset)[0]
    assert (hold["disposition"], hold["dataset_epoch"], hold["event_id"], hold["intent_status"]) == \
        ("held", intent["dataset_epoch"], event["id"], "pending")
    with connect(settings.database_url) as conn:
        timeline = collect(conn, case, "harbor")
    assert {e["kind"] for e in timeline} >= {"submission.dataset_fenced", "dataset.reset"}
    [retired_by] = [e for e in timeline if e["kind"] == "dataset.reset" and e["detail"]["case_epoch"] == "retired"]
    assert (retired_by["detail"]["dataset"], retired_by["detail"]["seed_calls"], retired_by["detail"]["seed_answers"]) \
        == (new_dataset, 1, 1) and retired_by["detail"]["seeded_at"]

    fresh_case = case_for(client, settings, client.app.state.store, f"WM-{uuid.uuid4().hex[:8]}")
    assert epoch_of(settings, fresh_case) == epoch_of(settings, case) + 1
    with connect(settings.database_url) as conn:
        opened = [e for e in collect(conn, fresh_case, "harbor") if e["kind"].startswith("dataset.")]
    assert [(e["kind"], e["detail"]["case_epoch"], e["detail"]["dataset"]) for e in opened] == \
        [("dataset.reset", "opened", new_dataset)]   # the event that retires it is not yet written
    new_intent = approve(client, settings, fresh_case, erp)
    assert new_intent["dataset"] == new_dataset
    assert go(settings, erp).action == "submitted"
    exactly_one_order(sandbox, new_intent, posts=1)
    assert destination(sandbox, intent["external_ref"])["orders"] == []   # still nothing for the old intent


# --- a job claimed at the moment of reset ----------------------------------------------------------------------------

def test_an_authorization_that_commits_first_may_still_send_and_its_answer_stays_on_the_old_intent(
        client, settings, sandbox, erp, case):
    """The attempt commits before the reset: it held the shared lock, and the reset could not get in. Its POST names
    the old dataset and reaches the sandbox after the reset retired it: DATASET_RETIRED, a conflict hold, never a
    no-create proof and never a second POST."""
    intent = approve(client, settings, case, erp)
    worker = Stops(settings, erp, "authorizing", "started").at("authorizing")   # holding the shared dataset lock
    assert busy_reset(settings, sandbox) == "RESET_BUSY"
    worker.release("authorizing")
    worker.at("started")                                       # the attempt committed; the POST is not yet sent
    harbor_reset(settings, sandbox)
    result = worker.result()
    assert result.detail["reason"] == "CONFLICT:DATASET_RETIRED"
    s = state(settings, case)
    assert (s["case"], s["intent"], len(s["attempts"]), s["proof"]) == \
        ("submission_hold", "outcome_unknown", 1, None)
    reset_at = rows(settings, "SELECT created_at FROM dataset_events ORDER BY seq DESC LIMIT 1")[0]["created_at"]
    assert s["attempts"][0]["started_at"] < reset_at
    assert fence_holds(settings, case) == []                   # authorized before the reset: not a fenced claim
    assert len(destination(sandbox, intent["external_ref"])["received"]) == 1


def test_a_reset_that_commits_first_fences_the_claim_waiting_on_it(client, settings, sandbox, erp, case):
    """The reset holds the exclusive lock while the worker's authorization holds the job, intent, case and identity
    locks and waits for the shared dataset lock. The reset takes none of those, so it commits; the claim then sees a
    retired epoch and authorizes nothing."""
    intent = approve(client, settings, case, erp)
    resetting = HeldReset(settings, sandbox)
    worker = threading.Thread(target=lambda: results.append(go(settings, erp)))
    results = []
    worker.start()
    wait_for_waiter(settings)                                  # the worker waits on the dataset lock, holding its rows
    waiting = rows(settings, "SELECT l.locktype, l.relation::regclass::text AS rel, l.mode FROM pg_locks l JOIN "
                             "pg_stat_activity a ON a.pid = l.pid WHERE a.datname = current_database() AND l.granted "
                             "AND l.pid IN (SELECT pid FROM pg_locks WHERE NOT granted)")
    assert {"jobs", "submission_intents", "cases"} <= {w["rel"] for w in waiting if w["locktype"] == "relation"}
    _takes_no_domain_lock_while_others_hold_rows(settings)
    resetting.release()
    worker.join(60)
    assert (results[0].action, results[0].detail["reason"]) == ("held", datasets.FENCED)
    assert state(settings, case)["attempts"] == [] and erp.sent == []
    assert destination(sandbox, intent["external_ref"])["received"] == []
    assert [h["disposition"] for h in fence_holds(settings, case)] == ["held"]


def _takes_no_domain_lock_while_others_hold_rows(settings):
    locks = _holder_locks(settings.database_url)
    advisory = {(r["classid"], r["objid"], r["mode"]) for r in locks if r["locktype"] == "advisory"}
    assert advisory == {(datasets.LOCK_NAMESPACE, datasets.LOCK_KEY, "ExclusiveLock")}
    assert not [r for r in locks if r["locktype"] == "tuple"]
    for r in locks:
        if r["locktype"] == "relation" and not r["rel"].startswith(("dataset_", "pg_")):
            assert r["mode"] == "AccessShareLock", r


# --- late evidence on the old intent ---------------------------------------------------------------------------------

def test_a_late_receipt_confirms_the_old_intent_and_nothing_is_evaluated_against_the_new_dataset(
        client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    sent = Paused(settings, erp, "sent")                       # the order exists in the old dataset; answer in hand
    new_dataset = harbor_reset(settings, sandbox)
    result = sent.release()
    assert result.action == "submitted"
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submitted", "confirmed")
    assert s["outcomes"][0]["classification"] == "CREATED" and s["outcomes"][0]["verified"]
    truth = exactly_one_order(sandbox, intent, posts=1)
    with psycopg.connect(sandbox.database_url) as conn:
        assert conn.execute("SELECT dataset FROM orders WHERE id = %s", (truth["orders"][0]["id"],)).fetchone()[0] == \
            intent["dataset"] != new_dataset


def test_a_late_lookup_reads_the_old_dataset_and_confirms_without_another_post(client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    assert go(settings, Scripted(sandbox, sends=[LOSE])).action == "retry_scheduled"   # committed, answer lost
    harbor_reset(settings, sandbox)
    due(settings, case)
    result = go(settings, NoPost(sandbox))                     # lookup-only, against the retired dataset
    assert result.action == "submitted"
    [lk] = lookups(settings, case)
    assert (lk["classification"], lk["verified"], lk["dataset"]) == ("FOUND", True, intent["dataset"])
    exactly_one_order(sandbox, intent, posts=1)
    assert fence_holds(settings, case) == []


def test_a_late_lookup_that_finds_nothing_schedules_lookups_only_and_never_posts_again(client, settings, sandbox, erp,
                                                                                         case):
    intent = approve(client, settings, case, erp)
    assert go(settings, Scripted(sandbox, sends=[LOSE])).action == "retry_scheduled"
    harbor_reset(settings, sandbox)
    due(settings, case)
    result = go(settings, NoPost(sandbox, lookups=[NOT_FOUND]))
    assert (result.action, result.detail["reason"]) == ("retry_scheduled", datasets.LOOKUP_ONLY)
    [hold] = fence_holds(settings, case)
    assert (hold["disposition"], hold["intent_status"]) == ("lookup_scheduled", "outcome_unknown")
    assert state(settings, case)["job"]["hold_reason"] == datasets.LOOKUP_ONLY
    due(settings, case)
    assert go(settings, NoPost(sandbox)).action == "submitted"   # the next lookup finds the committed order
    exactly_one_order(sandbox, intent, posts=1)


def test_conflict_verification_on_the_old_dataset_still_runs_and_resolves(client, admin_client, settings, sandbox, erp,
                                                                         case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    harbor_reset(settings, sandbox)
    assert verify(admin_client, intent).status_code == 201
    r = run_verify(settings, NoPost(sandbox))                  # lookup-only, never fenced, against intent.dataset
    assert (r.action, r.detail["reason"]) == ("done", cv.PROOF_FOUND)
    [c] = rows(settings, "SELECT id FROM submission_conflicts WHERE case_id = %s", case)
    r = resolve(admin_client, intent, [c["id"]])
    assert r.status_code == 201, r.text
    assert (r.json()["intent_status"], r.json()["case_status"]) == ("confirmed", "submitted")
    exactly_one_order(sandbox, intent)


# --- pause -----------------------------------------------------------------------------------------------------------

def test_a_reset_while_paused_changes_no_pause_record_and_the_parked_job_is_fenced_after_resume(
        client, admin_client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    assert pause(admin_client).status_code == 201
    assert go(settings, erp).detail["reason"] == "DISPATCH_PAUSED"
    before = rows(settings, "SELECT * FROM dispatch_control_events ORDER BY id")
    harbor_reset(settings, sandbox)
    assert rows(settings, "SELECT * FROM dispatch_control_events ORDER BY id") == before
    assert admin_client.get("/api/admin/dispatch").json()["paused"]
    assert unpause(admin_client).status_code == 201
    result = go(settings, erp)
    assert (result.action, result.detail["reason"]) == ("held", datasets.FENCED)
    assert destination(sandbox, intent["external_ref"])["received"] == []


# --- approval against reset ------------------------------------------------------------------------------------------

def _hooked(approver_settings, client, point):
    reached, gate = threading.Event(), threading.Event()

    def hook(p):
        if p == point:
            reached.set()
            assert gate.wait(60)

    return TestClient(create_app(approver_settings, client.app.state.store, hook=hook), headers=SAME_ORIGIN), \
        reached, gate


def test_race_an_approval_holding_the_lock_finishes_and_its_intent_is_fenced(approver_settings, client, settings,
                                                                             sandbox, erp, case):
    approvable(client, settings, case, SandboxLive(erp))
    body = body_from(preview(client, case))
    hooked, reached, gate = _hooked(approver_settings, client, "approval_before_commit")
    out = []
    approving = threading.Thread(target=lambda: out.append(hooked.post(f"/api/cases/{case}/approve", json=body)))
    approving.start()
    assert reached.wait(60)                                    # the intent is inserted; the shared lock is held
    assert busy_reset(settings, sandbox) == "RESET_BUSY"
    gate.set()
    approving.join(60)
    assert out[0].status_code == 201, out[0].text
    harbor_reset(settings, sandbox)
    assert go(settings, erp).detail["reason"] == datasets.FENCED


def test_race_a_reset_committed_first_refuses_the_approval_waiting_on_it(client, settings, sandbox, erp, case):
    approvable(client, settings, case, SandboxLive(erp))
    body = body_from(preview(client, case))
    resetting = HeldReset(settings, sandbox)
    out = []
    approving = threading.Thread(target=lambda: out.append(client.post(f"/api/cases/{case}/approve", json=body)))
    approving.start()
    wait_for_waiter(settings)                                  # readiness waits on the dataset lock, holding the case
    resetting.release()
    approving.join(60)
    r = out[0]
    assert (r.status_code, r.json()["error"]["code"]) == (409, "DATASET_RETIRED"), r.text
    assert rows(settings, "SELECT count(*) AS n FROM submission_intents WHERE case_id = %s", case)[0]["n"] == 0
    readiness = view(client, case)["approval"]
    assert [x["code"] for x in readiness["refusals"]] == ["DATASET_RETIRED"]


def test_stale_facts_from_the_old_dataset_are_refused_until_revalidated(client, settings, sandbox, erp, case):
    approvable(client, settings, case, SandboxLive(erp))
    body = body_from(preview(client, case))
    harbor_reset(settings, sandbox)
    fresh_case = case_for(client, settings, client.app.state.store, f"WM-{uuid.uuid4().hex[:8]}")
    stale = SandboxLive(erp)
    stale.dataset = "harbor-v1-not-the-bound-one"
    approvable_refusals = []
    try:
        approvable(client, settings, fresh_case, stale)
    except AssertionError:
        approvable_refusals = [x["code"] for x in view(client, fresh_case)["approval"]["refusals"]]
    assert approvable_refusals == ["DATASET_MISMATCH"]
    r = client.post(f"/api/cases/{case}/approve", json=body)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "DATASET_RETIRED")


# --- epoch isolation -------------------------------------------------------------------------------------------------

def test_the_same_po_in_two_epochs_shares_nothing(client, settings, store, sandbox, erp):
    po = f"WM-{uuid.uuid4().hex[:8]}"
    old = case_for(client, settings, store, po)
    old_intent = approve(client, settings, old, erp)           # open: in one epoch it would block a second approval
    harbor_reset(settings, sandbox)
    new = case_for(client, settings, store, po)
    ident = rows(settings, "SELECT role, logical_case_id, dataset_epoch FROM case_identities WHERE case_id = %s", new)
    assert ident == [{"role": "logical", "logical_case_id": None, "dataset_epoch": epoch_of(settings, old) + 1}]
    assert rows(settings, "SELECT count(*) AS n FROM case_links WHERE case_id = %s OR logical_case_id = %s",
                new, new)[0]["n"] == 0
    new_intent = approve(client, settings, new, erp)            # no PRIOR_SUBMISSION_UNRESOLVED across epochs
    # The reference is derived from the PO, so it repeats; each dataset is its own namespace at the destination.
    assert rows(settings, "SELECT count(*) AS n FROM case_links WHERE case_id = %s", old)[0]["n"] == 0
    assert new_intent["dataset"] == open_dataset() != old_intent["dataset"]
    assert go(settings, erp).action == "held"                  # the old intent: fenced
    assert go(settings, erp).action == "submitted"             # the new one: sent to the new dataset
    exactly_one_order(sandbox, new_intent, posts=1)


def test_the_database_refuses_an_intent_or_attempt_outside_the_open_epoch(client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    copy = ("INSERT INTO submission_intents (id, approval_id, case_id, scope, customer_id, po_normalized, dataset, "
            "external_ref, external_ref_version, idempotency_key, command, business_sha256, command_sha256) "
            "SELECT %(id)s::uuid, approval_id, case_id, scope, customer_id, po_normalized, %(dataset)s, external_ref, "
            "external_ref_version, 'harbor-intent-' || %(id)s::text, command, business_sha256, command_sha256 "
            "FROM submission_intents WHERE id = %(of)s")

    def refused(constraint, sql, params):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation) as err:
            conn.execute(sql, params)
        assert err.value.diag.constraint_name == constraint, err.value

    refused("submission_intents_dataset_mismatch", copy,
            {"id": str(uuid.uuid4()), "dataset": "harbor-v1-elsewhere", "of": intent["id"]})
    harbor_reset(settings, sandbox)
    refused("submission_intents_dataset_retired", copy,
            {"id": str(uuid.uuid4()), "dataset": intent["dataset"], "of": intent["id"]})
    refused("submission_attempts_dataset_retired",
            "INSERT INTO submission_attempts (intent_id, attempt_no, job_id, fencing_token, idempotency_key, "
            "command_sha256, body_sha256) SELECT id, 1, 1, 1, idempotency_key, command_sha256, command_sha256 "
            "FROM submission_intents WHERE id = %(of)s", {"of": intent["id"]})
