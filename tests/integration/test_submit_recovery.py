"""Recovery of failed or uncertain submissions (RC1-749, ADR 0021) against real Postgres, S3 and the sandbox ERP:
AT-20..24, reconciliation by lookup then the same key, the retry budget and its exhaustion, late and contradictory
evidence under the shared intent lock, evidence behind terminal states, and the administrator's resume.

Every "one order" and "no order" is read from the destination's own tables (orders, reservations, received requests)
after every worker and fault has settled, never from Harbor's status.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from harbor import retry_policy as policy
from harbor import submit_worker
from harbor.api.app import create_app
from harbor.approval import _submission_conflict
from harbor.db import connect
from harbor.erp import CreateOutcome, ErpAdapter, classify, classify_lookup
from harbor.states import TransitionRefused, transition
from harbor.submit_worker import DEFAULT_ENV, Env, utc_now
from harbor.worker import work_one
from sandbox_erp.app import create_app as create_sandbox
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_approval import approver_settings, case, client  # noqa: F401
from tests.integration.test_corrections import order, text_for
from tests.integration.test_sandbox_erp import API, admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_worker import (  # noqa: F401
    SECRET,
    Recorder,
    _kill,
    approve,
    conflicts,
    destination,
    erp,
    expire_lease,
    fault,
    fresh_dataset,
    intent_of,
    lookups,
    receipt_for,
    remote,
    state,
)
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import response

LOSE = object()   # a Scripted step: call the destination for real, then lose its answer in transit
NOT_FOUND = (404, b'{"error": {"code": "NOT_FOUND", "message": "not visible"}}')
REJECTION = (422, json.dumps({"rejected": True, "no_order_created": True, "no_stock_reserved": True,
                              "reasons": [{"code": "INSUFFICIENT_STOCK"}]}).encode())
EARLY = Env(draw=lambda: 0.0)     # no jitter: waits are exactly 5, 10, 20, ... seconds


class Scripted(Recorder):
    """The real sandbox, with chosen answers substituted for chosen calls (None = the real call)."""

    def __init__(self, sandbox, sends=(), lookups=()):
        super().__init__("http://sandbox", API, client=TestClient(create_sandbox(sandbox)))
        self.sends, self.lookup_script, self.looked = list(sends), list(lookups), []

    def send_order(self, body, key):
        step = self.sends.pop(0) if self.sends else None
        if step is None:
            return super().send_order(body, key)
        self.sent.append((body, key))
        if step is LOSE:
            ErpAdapter.send_order(self, body, key)
            return CreateOutcome("UNKNOWN", None, None, detail="transport: response lost")
        return classify(*step)

    def lookup_by_external_reference(self, dataset, external_ref):
        step = self.lookup_script.pop(0) if self.lookup_script else None
        out = super().lookup_by_external_reference(dataset, external_ref) if step is None else classify_lookup(*step)
        self.looked.append(out.kind)
        return out


def fresh(sandbox) -> Recorder:
    return Recorder("http://sandbox", API, client=TestClient(create_sandbox(sandbox)))


def go(settings, adapter, hook=submit_worker._noop, env=DEFAULT_ENV, lease=None):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        if lease is None:
            return submit_worker.work_one(conn, adapter, hook, env)
        return submit_worker.work_one(conn, adapter, hook, env, lease)


def due(settings, case_id) -> None:
    """Test-only: make a scheduled retry due now instead of waiting for its backoff."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET not_before = now() WHERE case_id = %s AND kind = 'submit' "
                     "AND state = 'retry_scheduled'", (case_id,))


def until_settled(settings, case_id, adapter, limit=20, env=DEFAULT_ENV) -> list:
    results = []
    for _ in range(limit):
        due(settings, case_id)
        r = go(settings, adapter, env=env)
        results.append(r)
        if r is None or r.action != "retry_scheduled":
            return results
    raise AssertionError("did not settle")


def job(settings, case_id) -> dict:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM jobs WHERE case_id = %s AND kind = 'submit'", (case_id,)).fetchone()


def wait_seconds(settings, case_id) -> float:
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute("SELECT extract(epoch FROM not_before - now()) FROM jobs WHERE case_id = %s "
                            "AND kind = 'submit'", (case_id,)).fetchone()[0]


def base_quantity(intent) -> int:
    return sum(ln["base_quantity"] for ln in intent["command"]["lines"])


def exactly_one_order(sandbox, intent, posts=None):
    truth = destination(sandbox, intent["external_ref"])
    assert len(truth["orders"]) == 1 and truth["orders"][0]["payload"] == intent["command"]
    assert truth["reserved"] == base_quantity(intent)                       # reserved once, not per request
    assert {r["idempotency_key"] for r in truth["received"]} == {intent["idempotency_key"]}   # never a new key
    if posts is not None:
        assert len(truth["received"]) == posts
    return truth


@pytest.fixture
def admin_client(settings, store):
    return TestClient(create_app(dataclasses.replace(settings, dev_roles=("administrator",)), store),
                      headers=SAME_ORIGIN)


def resume(admin_client, intent, reason="ERP outage over; continue the same intent", request_id=None):
    return admin_client.post(f"/api/submissions/{intent['id']}/resume",
                             json={"reason": reason, "client_request_id": request_id or f"rs-{uuid.uuid4()}"})


class Paused:
    """Run a worker in a thread that stops at a hook point until released."""

    def __init__(self, settings, adapter, point, lease=None):
        self.reached, self.gate, self.results = threading.Event(), threading.Event(), []

        def hook(p):
            if p == point:
                self.reached.set()
                assert self.gate.wait(60)

        self.thread = threading.Thread(target=lambda: self.results.append(go(settings, adapter, hook, lease=lease)))
        self.thread.start()
        assert self.reached.wait(60)

    def release(self):
        self.gate.set()
        self.thread.join(60)
        return self.results[0]


# Two live workers (AT-22 and the measurements): the destination holds worker A's commit this long. Worker B must
# claim after A's lease runs out and before this hold ends, or A finishes first and B finds nothing (RC1-797).
HELD_COMMIT_SECONDS = 3


def until_lease_expired(settings, case_id, timeout=30.0) -> None:
    """Wait until Postgres says the case's newest submit job's lease has run out, by the claim's own test
    (lease_until < now()), instead of sleeping for a guess. Fails at once if the job stopped running first."""
    deadline = time.monotonic() + timeout
    with psycopg.connect(settings.database_url, autocommit=True) as conn:   # autocommit: now() moves per poll
        while True:
            state, expired = conn.execute(
                "SELECT state, lease_until < now() FROM jobs WHERE case_id = %s AND kind = 'submit' "
                "ORDER BY id DESC LIMIT 1", (case_id,)).fetchone()
            assert state == "running", f"submit job is {state} before its lease ran out"
            if expired:
                return
            assert time.monotonic() < deadline, "the lease did not run out"
            time.sleep(0.02)


def take_over(settings, adapter):
    """Worker B's claim, once A's lease has run out and while the destination still holds A's commit."""
    result = go(settings, adapter)
    assert result is not None, "worker B found nothing claimable: worker A's held commit finished first (RC1-797)"
    return result


# --- AT-20 / AT-21 / AT-24: an order committed whose answer was lost -------------------------------------------------

def test_at20_commit_then_lost_response_is_confirmed_by_lookup_without_a_second_post(client, settings, sandbox, erp,
                                                                                     http, case, remote):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "drop_response_after_commit", hold_seconds=4)
    first = go(settings, remote)                                  # a real socket timeout after the commit
    assert first.action == "retry_scheduled" and first.detail["detail"].startswith("timeout")
    assert state(settings, case)["case"] == "outcome_unknown"
    due(settings, case)
    second = go(settings, erp)
    assert second.action == "submitted" and second.detail["confirmed_by"].startswith("lookup:")
    assert erp.sent == []                                         # confirmed without sending anything again
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    [lk] = lookups(settings, case)
    assert lk["classification"] == "FOUND" and lk["verified"] and lk["applied"]
    assert intent_of(settings, case)["confirmed_lookup_id"] == lk["id"]
    exactly_one_order(sandbox, intent, posts=1)


def test_at24_lookup_says_absent_after_commit_and_the_same_key_reconciles(client, settings, sandbox, http, case):
    erp = Scripted(sandbox, sends=[LOSE])                          # committed; the answer is lost in transit
    intent = approve(client, settings, case, erp)
    fault(http, intent, "delay_lookup_visibility", seconds=120)
    assert go(settings, erp).action == "retry_scheduled"
    due(settings, case)
    result = go(settings, erp)
    assert erp.looked == ["NOT_VISIBLE"]                           # not proof of absence...
    assert result.action == "submitted" and result.detail["confirmed_by"].startswith("outcome:")
    s = state(settings, case)
    assert [o["replayed"] for o in s["outcomes"]] == [False, True]  # ...so the same key replayed the original
    assert [o["classification"] for o in s["outcomes"]] == ["UNKNOWN", "CREATED"]
    exactly_one_order(sandbox, intent, posts=2)


# --- AT-22: two live workers after lease expiry -----------------------------------------------------------------------

@pytest.mark.parametrize("late_first", [True, False])
def test_at22_two_live_workers_after_lease_expiry_make_one_order(client, settings, sandbox, erp, http, case,
                                                                 late_first):
    """Worker A's create sleeps inside the destination's transaction past A's lease. Worker B reclaims, looks the
    order up (not visible: A has not committed), and sends the same key, which waits for A's commit and replays it.
    A's answer arrives after B took over, before or after B's: fenced out, kept as evidence, consistent."""
    intent = approve(client, settings, case, erp)
    fault(http, intent, "delay_before_commit", seconds=HELD_COMMIT_SECONDS)
    a = Paused(settings, fresh(sandbox), "started", lease=1)
    a.gate.set()                                                    # A sends at once; the destination holds it
    until_lease_expired(settings, case)                             # A's lease runs out while its create sleeps
    worker_b = fresh(sandbox)
    if late_first:
        b = Paused(settings, worker_b, "started")                  # B is about to send; A finishes first
        a.thread.join(60)
        b_result = b.release()
    else:
        b_result = take_over(settings, worker_b)
        a.thread.join(60)
    a_result = a.results[0]
    assert a_result.action == "stale" and a_result.detail["classification"] == "CREATED"
    assert b_result.action == "submitted"
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submitted", "confirmed")
    assert [o["applied"] for o in s["outcomes"]] == [False, True]   # A's answer is evidence, B's decided
    assert len({o["order_id"] for o in s["outcomes"]}) == 1 and conflicts(settings, case) == []
    exactly_one_order(sandbox, intent, posts=2)


def test_a_duplicate_replayed_concurrently_at_the_destination_makes_one_order(client, settings, sandbox, erp, http,
                                                                              case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "replay_concurrently")
    assert go(settings, erp).action == "submitted"
    exactly_one_order(sandbox, intent)


# --- AT-23: throttling, outages and the budget -----------------------------------------------------------------------

def test_at23_throttling_honors_retry_after_and_backs_off_then_creates_once(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    admin(http, "/admin/faults", kind="temporary_429", external_ref=intent["external_ref"], params={"retry_after": 7},
          times=3)
    waits = []
    for _ in range(3):
        r = go(settings, erp, env=EARLY)
        assert r.action == "retry_scheduled" and r.detail["reason"] == "THROTTLED"
        waits.append(round(wait_seconds(settings, case)))
        assert go(settings, erp) is None                           # never claimed before not_before
        due(settings, case)
    assert waits == [7, 10, 20]                                     # Retry-After 7 s, then backoff 10 s, 20 s
    assert go(settings, erp).action == "submitted"
    assert lookups(settings, case) == []                            # every attempt was proven not created
    exactly_one_order(sandbox, intent, posts=4)


def test_at23_throttled_past_the_dispatch_budget_exhausts_keeping_not_created_then_resumes(
        client, admin_client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    admin(http, "/admin/faults", kind="temporary_429", external_ref=intent["external_ref"], params={"retry_after": 1},
          times=11)
    *_, last = until_settled(settings, case, erp)
    assert last.action == "exhausted" and last.detail["reason"] == policy.EXHAUSTED
    assert (last.detail["remote_outcome"], last.detail["dispatches"]) == ("not_created", policy.MAX_DISPATCHES)
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submission_hold", "dispatching", "exhausted")
    assert s["events"][-1][3]["remote_outcome"] == "not_created"
    truth = destination(sandbox, intent["external_ref"])
    assert truth["orders"] == [] and truth["reserved"] == 0 and len(truth["received"]) == policy.MAX_DISPATCHES

    r = resume(admin_client, intent)
    assert r.status_code == 201 and (r.json()["resume"]["case_from"], r.json()["resume"]["case_to"]) == (
        "submission_hold", "submitting")
    assert job(settings, case)["window_started_at"] is None         # the new window opens at its first claim
    *_, done = until_settled(settings, case, erp)                   # three 429s left, then created
    assert done.action == "submitted"
    exactly_one_order(sandbox, intent, posts=policy.MAX_DISPATCHES + 4)


def test_at23_an_outage_past_the_budget_keeps_the_outcome_unknown_and_resume_continues_the_intent(
        client, admin_client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    admin(http, "/admin/faults", kind="transient_5xx", external_ref=intent["external_ref"], params={"status": 503},
          times=policy.MAX_DISPATCHES)
    results = until_settled(settings, case, erp)
    assert [r.action for r in results] == ["retry_scheduled"] * policy.MAX_DISPATCHES + ["exhausted"]
    assert results[-1].detail["remote_outcome"] == "unknown"
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submission_hold", "outcome_unknown", "exhausted")
    assert len(s["attempts"]) == policy.MAX_DISPATCHES               # no ninth POST...
    assert len(lookups(settings, case)) == policy.MAX_DISPATCHES      # ...but a final lookup after the eighth
    assert s["job"]["attempts"] == policy.MAX_DISPATCHES + 1          # nine claims: MAX_CLAIMS never stopped a retry
    assert destination(sandbox, intent["external_ref"])["orders"] == []

    r = resume(admin_client, intent)
    assert r.status_code == 201 and r.json()["resume"]["case_to"] == "outcome_unknown"   # reconcile first
    result = go(settings, erp)
    assert result.action == "submitted"
    assert job(settings, case)["window_claims"] == 1
    exactly_one_order(sandbox, intent, posts=policy.MAX_DISPATCHES + 1)


def test_the_final_lookup_confirms_an_eighth_attempt_that_committed(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    admin(http, "/admin/faults", kind="transient_5xx", external_ref=intent["external_ref"], params={"status": 503},
          times=policy.MAX_DISPATCHES - 1)
    fault(http, intent, "drop_response_after_commit", hold_seconds=0)
    results = until_settled(settings, case, erp)
    assert results[-1].action == "submitted" and results[-1].detail["confirmed_by"].startswith("lookup:")
    assert len(state(settings, case)["attempts"]) == policy.MAX_DISPATCHES
    exactly_one_order(sandbox, intent, posts=policy.MAX_DISPATCHES)


def test_a_claim_after_the_window_exhausts_without_calling_the_destination(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)
    assert go(settings, erp).action == "retry_scheduled"
    due(settings, case)
    later = Env(clock=lambda: utc_now() + timedelta(seconds=policy.WINDOW_SECONDS + 60))
    erp.sent.clear()
    r = go(settings, erp, env=later)
    assert r.action == "exhausted" and r.detail["remote_outcome"] == "unknown"
    assert erp.sent == [] and lookups(settings, case) == []


def test_a_wait_longer_than_the_window_exhausts_and_resume_never_schedules_before_it(
        client, admin_client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "temporary_429", retry_after=1_900)
    r = go(settings, erp)
    assert r.action == "exhausted" and r.detail["reason"] == policy.THROTTLE_EXCEEDS_WINDOW
    assert resume(admin_client, intent).status_code == 201
    j = job(settings, case)
    assert j["state"] == "retry_scheduled" and j["not_before"] >= j["remote_not_before"]
    assert j["remote_not_before"] - utc_now() > timedelta(seconds=1_800)
    assert go(settings, erp) is None                                 # the destination's wait still holds


# --- rejection while reconciling -------------------------------------------------------------------------------------

def test_a_rejection_while_reconciling_closes_the_intent_with_its_own_answer_as_proof(client, settings, sandbox, erp,
                                                                                      http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)
    go(settings, erp)
    fault(http, intent, "reject_before_create")
    due(settings, case)
    r = go(settings, erp)
    assert r.action == "rejected"
    s = state(settings, case)
    second = s["attempts"][1]["id"]
    assert (s["case"], s["intent"]) == ("draft_ready", "rejected_no_create")          # reopened (RC1-767)
    assert [e[:2] for e in s["events"][-2:]] == [("outcome_unknown", "submission_rejected"),
                                                 ("submission_rejected", "draft_ready")]
    assert s["proof"]["attempt_id"] == second == intent_of(settings, case)["rejected_attempt_id"]
    truth = destination(sandbox, intent["external_ref"])
    assert truth["orders"] == [] and truth["reserved"] == 0
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE submission_intents SET status = 'dispatching' WHERE id = %s", (intent["id"],))


# --- contradictory and late evidence under the shared intent lock ----------------------------------------------------

def test_a_created_answer_arriving_before_a_rejection_is_decided_blocks_releasing_the_po(client, settings, sandbox,
                                                                                         erp, case):
    """Deliberately inconsistent destination evidence (the normal contract never answers both for one key). A's create
    answer (an order) lands while B holds a rejection for the same key. B's decision reads both under
    the intent lock: a conflict, held, and the PO stays reserved."""
    intent = approve(client, settings, case, erp)
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case)
    b = Paused(settings, Scripted(sandbox, sends=[REJECTION], lookups=[NOT_FOUND]), "sent")
    assert a.release().action == "stale"
    result = b.release()
    assert result.action == "held" and result.detail == {"reason": "RECEIPT_CONFLICT",
                                                         "codes": ["CREATED_AND_REJECTED"]}
    s = state(settings, case)
    assert (s["case"], s["intent"], s["proof"]) == ("submission_hold", "outcome_unknown", None)   # never released
    [c] = conflicts(settings, case)
    assert c["codes"] == ["CREATED_AND_REJECTED"] and c["intent_status"] == "outcome_unknown"
    exactly_one_order(sandbox, intent)


def test_a_created_answer_arriving_after_a_rejection_records_an_audited_conflict(client, settings, sandbox, erp, case,
                                                                                caplog):
    """Deliberately inconsistent destination evidence: the real sandbox commits A's order while a scripted answer gives
    B a no-create rejection for the same key. The normal sandbox contract never answers both for one key."""
    intent = approve(client, settings, case, erp)
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case)
    assert go(settings, Scripted(sandbox, sends=[REJECTION], lookups=[NOT_FOUND])).action == "rejected"
    caplog.set_level("ERROR")
    assert a.release().action == "stale"
    s = state(settings, case)
    # Terminal stays terminal. The rejection had already reopened review (RC1-767); the late conflict does not move
    # the case, it blocks approving the PO (test_reopen.py proves that end to end).
    assert (s["case"], s["intent"]) == ("draft_ready", "rejected_no_create")
    [c] = conflicts(settings, case)
    assert c["codes"] == ["CREATED_AND_REJECTED"] and c["intent_status"] == "rejected_no_create"
    assert c["trigger_ref"] == f"outcome:{s['attempts'][0]['id']}"
    assert any("ALERT submission conflict" in r.message for r in caplog.records)
    with connect(settings.database_url) as conn:                    # nothing new is approved for this PO
        ident = conn.execute("SELECT scope, dataset_epoch, customer_id, po_normalized FROM submission_intents "
                             "WHERE id = %s",
                             (intent["id"],)).fetchone()
        assert _submission_conflict(conn, ident)["id"] == c["id"]
    exactly_one_order(sandbox, intent)


def test_contradictory_evidence_after_confirmation_keeps_the_receipt_and_raises_a_conflict(client, settings, sandbox,
                                                                                           erp, http, case, caplog):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "mismatched_receipt", mutation="subtotal")
    a = Paused(settings, fresh(sandbox), "sent")                    # A holds a wrong receipt
    expire_lease(settings, case)
    assert go(settings, erp).action == "submitted"                  # B's lookup sees the true one
    caplog.set_level("ERROR")
    assert a.release().action == "stale"
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submitted", "confirmed")   # the verified receipt and the PO are kept
    [c] = conflicts(settings, case)
    assert c["codes"] == ["RECEIPTS_DISAGREE"] and c["intent_status"] == "confirmed"
    assert any("ALERT submission conflict" in r.message for r in caplog.records)
    exactly_one_order(sandbox, intent, posts=1)


def test_evidence_landing_between_a_lookup_and_its_decision_is_seen_by_the_decision(client, settings, sandbox, erp,
                                                                                    http, case):
    """The race the shared lock closes: B has a verified lookup in hand; A's wrong receipt is recorded first. B's
    decision, under the intent lock, reads A's evidence too and holds instead of confirming."""
    intent = approve(client, settings, case, erp)
    fault(http, intent, "mismatched_receipt", mutation="subtotal")
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case)
    b = Paused(settings, fresh(sandbox), "looked_up")
    assert a.release().action == "stale"
    result = b.release()
    assert result.action == "held" and result.detail["reason"] == "RECEIPT_CONFLICT"
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submission_hold", "outcome_unknown")
    assert [c["codes"] for c in conflicts(settings, case)] == [["RECEIPTS_DISAGREE"]]
    exactly_one_order(sandbox, intent, posts=1)


def test_a_lookup_by_a_worker_that_lost_its_claim_is_kept_as_evidence(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)
    go(settings, erp)
    due(settings, case)
    a = Paused(settings, fresh(sandbox), "looked_up")
    expire_lease(settings, case)
    assert go(settings, erp).action == "submitted"
    assert a.release().action == "stale"
    assert sorted(lk["applied"] for lk in lookups(settings, case)) == [False, True]   # the live one decided
    assert conflicts(settings, case) == []
    exactly_one_order(sandbox, intent, posts=2)


# --- evidence behind terminal states, and the case guard -------------------------------------------------------------

def test_terminal_states_need_their_own_persisted_evidence(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)
    go(settings, erp)
    [attempt] = state(settings, case)["attempts"]
    refused = [
        ("UPDATE submission_intents SET status = 'confirmed', confirmed_attempt_id = %s WHERE id = %s",
         (attempt["id"], intent["id"])),                                           # an UNKNOWN answer
        ("UPDATE submission_intents SET status = 'rejected_no_create', rejected_attempt_id = %s, no_create_proof = %s "
         "WHERE id = %s", (attempt["id"], Jsonb({"classification": "REJECTED", "no_order_created": True,
                                                 "no_stock_reserved": True, "attempt_id": attempt["id"]}),
                           intent["id"])),
    ]
    for sql, args in refused:
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(sql, args)
    with connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        transition(conn, case, "submitted", actor="dev:local", reason="looks fine to me")
    with connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        transition(conn, case, "submission_rejected", actor="dev:local", reason="probably failed")
    assert state(settings, case)["case"] == "outcome_unknown"


# --- the administrator's resume ---------------------------------------------------------------------------------------

def _exhausted(settings, sandbox, erp, http, case, client):
    intent = approve(client, settings, case, erp)
    admin(http, "/admin/faults", kind="transient_5xx", external_ref=intent["external_ref"], params={"status": 503},
          times=policy.MAX_DISPATCHES)
    assert until_settled(settings, case, erp)[-1].action == "exhausted"
    return intent


@pytest.mark.parametrize("roles", [("viewer",), ("reviewer",), ("approver",), ("reviewer", "approver")])
def test_only_an_administrator_resumes_a_submission(settings, store, client, sandbox, erp, http, case, roles):
    intent = _exhausted(settings, sandbox, erp, http, case, client)
    other = TestClient(create_app(dataclasses.replace(settings, dev_roles=roles), store), headers=SAME_ORIGIN)
    assert resume(other, intent).status_code == 403
    assert job(settings, case)["state"] == "exhausted"


def test_resume_needs_a_reason_and_is_idempotent_under_concurrency(client, admin_client, settings, sandbox, erp, http,
                                                                    case):
    intent = _exhausted(settings, sandbox, erp, http, case, client)
    assert resume(admin_client, intent, reason=" ").json()["error"]["code"] == "REASON_REQUIRED"
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda _: resume(admin_client, intent), range(6)))
    assert sorted(a.status_code for a in answers) == [200] * 5 + [201]
    assert {a.json()["outcome"] for a in answers if a.status_code == 200} == {"already_resumed"}
    first = next(a for a in answers if a.status_code == 201)
    rid = first.json()["resume"]["id"]
    assert {a.json()["resume"]["id"] for a in answers} == {rid}     # one resume; the budget reset once
    with connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM submission_resumes WHERE intent_id = %s",
                            (intent["id"],)).fetchone()["n"] == 1
        req = conn.execute("SELECT client_request_id FROM submission_resumes WHERE id = %s", (rid,)).fetchone()
    again = resume(admin_client, intent, request_id=req["client_request_id"])
    assert again.status_code == 200 and again.json()["outcome"] == "replayed"
    assert go(settings, erp).action == "submitted"
    late = resume(admin_client, intent)
    assert (late.status_code, late.json()["error"]["code"]) == (409, "NOT_HELD")


def test_a_hold_that_a_retry_cannot_change_is_not_resumable(client, admin_client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "mismatched_receipt", mutation="subtotal")
    assert go(settings, erp).detail["reason"] == "RECEIPT_MISMATCH"
    r = resume(admin_client, intent)
    assert (r.status_code, r.json()["error"]["code"], r.json()["error"]["hold_reason"]) == (
        409, "NOT_RESUMABLE", "RECEIPT_MISMATCH")
    assert state(settings, case)["case"] == "submission_hold"


def test_a_resume_request_id_belongs_to_one_submission(client, admin_client, settings, store, sandbox, erp, http,
                                                       case):
    first = _exhausted(settings, sandbox, erp, http, case, client)
    po = f"WM-{uuid.uuid4().hex[:8]}"
    second_case = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    second = _exhausted(settings, sandbox, erp, http, second_case, client)
    rid = f"rs-{uuid.uuid4()}"
    assert resume(admin_client, first, request_id=rid).status_code == 201
    r = resume(admin_client, second, request_id=rid)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "REQUEST_ID_REUSED")
    assert job(settings, second_case)["state"] == "exhausted"


# --- hostile lookups --------------------------------------------------------------------------------------------------

def test_values_a_lookup_sent_never_reach_logs_events_or_results(client, settings, sandbox, erp, case, caplog):
    intent = approve(client, settings, case, erp)
    planted = receipt_for(intent)
    planted["customer_id"] = SECRET
    planted["subtotal"] = 1e400
    body = json.dumps(planted).replace("Infinity", "1e400").encode()
    adapter = Scripted(sandbox, sends=[(503, json.dumps({"error": {"code": SECRET}}).encode())],
                       lookups=[(200, body)])
    go(settings, adapter)
    due(settings, case)
    caplog.set_level("DEBUG")
    result = go(settings, adapter)
    assert result.action == "held" and result.detail["reason"] == "RECEIPT_MISMATCH"
    assert SECRET not in caplog.text and SECRET not in json.dumps(result.detail)
    s = state(settings, case)
    assert SECRET not in json.dumps(s["events"], default=str) and SECRET not in (s["job"]["hold_reason"] or "")
    [lk] = lookups(settings, case)
    assert lk["classification"] == "FOUND" and not lk["verified"]
    assert SECRET in json.dumps(lk["response"]) and "1e400" in lk["response_raw"]   # kept as protected evidence
    assert destination(sandbox, intent["external_ref"])["orders"] == []


# --- the 0010 throttles the migration had to schedule -----------------------------------------------------------------

class Canned429(ErpAdapter):
    def __init__(self, retry_after):
        self.retry_after = retry_after

    def send_order(self, body, key):
        return classify(429, b'{"error": {"code": "THROTTLED", "no_order_created": true}}', self.retry_after)


@pytest.mark.parametrize(("retry_after", "job_state", "case_status"), [
    ("86401", "exhausted", "submission_hold"),     # 0010 refused to schedule a wait above a day: still refused
    ("soon", "retry_scheduled", "submitting"),     # unusable: back off from the recorded answer
])
def test_the_migration_reads_the_recorded_reason_of_an_unscheduled_throttle(client, settings, sandbox, erp, case,
                                                                            retry_after, job_state, case_status):
    approve(client, settings, case, erp)
    go(settings, Canned429(retry_after))
    with connect(settings.database_url) as conn:
        try:
            # Recreate the row exactly as 0010 left it, then run 0011's backfill on it. Rolled back afterwards.
            conn.execute("ALTER TABLE jobs DROP CONSTRAINT jobs_retry_has_time")
            conn.execute("ALTER TABLE cases DISABLE TRIGGER cases_transition")
            conn.execute("UPDATE cases SET status = 'submitting' WHERE id = %s", (case,))
            conn.execute("ALTER TABLE cases ENABLE TRIGGER cases_transition")
            conn.execute("UPDATE jobs SET state = 'retry_scheduled', hold_reason = 'THROTTLED', not_before = NULL, "
                         "remote_not_before = NULL WHERE case_id = %s AND kind = 'submit'", (case,))
            assert conn.execute("SELECT submission_backfill_unscheduled_throttles('test') AS n").fetchone()["n"] == 1
            j = conn.execute("SELECT * FROM jobs WHERE case_id = %s AND kind = 'submit'", (case,)).fetchone()
            status = conn.execute("SELECT status FROM cases WHERE id = %s", (case,)).fetchone()["status"]
            assert (j["state"], status) == (job_state, case_status)
            if job_state == "exhausted":
                # 0010 never recorded how long the wait was: unresolved, not assumed to be a day.
                assert j["hold_reason"] == "THROTTLE_EXCEEDS_WINDOW" and j["remote_wait_unresolved"]
                assert j["remote_not_before"] is None
                event = conn.execute("SELECT actor, ref FROM case_events WHERE case_id = %s ORDER BY id DESC LIMIT 1",
                                     (case,)).fetchone()
                assert event["actor"] == "test" and event["ref"]["remote_outcome"] == "not_created"
            else:
                assert j["not_before"] is not None and j["remote_not_before"] is None
        finally:
            conn.rollback()


def test_a_transition_refused_for_the_wrong_intent_state(client, settings, sandbox, erp, http, case):
    """submission_hold -> approved needs a pending intent; the resume code never picks it otherwise, and the database
    refuses it too."""
    intent = approve(client, settings, case, erp)
    fault(http, intent, "mismatched_receipt", mutation="subtotal")
    go(settings, erp)
    with connect(settings.database_url) as conn, pytest.raises((psycopg.errors.CheckViolation, TransitionRefused)):
        with conn.transaction():
            transition(conn, case, "approved", actor="dev:local", reason="try again")


# --- review of 793b145: the three gaps -------------------------------------------------------------------------------

def test_a_two_day_retry_after_is_kept_whole_through_a_resume(client, admin_client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "temporary_429", retry_after=172_800)
    assert go(settings, erp).detail["reason"] == policy.THROTTLE_EXCEEDS_WINDOW
    assert resume(admin_client, intent).status_code == 201
    j = job(settings, case)
    assert j["not_before"] >= j["remote_not_before"] > utc_now() + timedelta(seconds=172_700)   # not a day early
    assert not j["remote_wait_unresolved"]
    assert go(settings, erp) is None
    assert len(destination(sandbox, intent["external_ref"])["received"]) == 1


def test_an_unresolved_destination_wait_cannot_be_resumed(client, admin_client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    assert go(settings, Canned429("inf")).detail["reason"] == policy.THROTTLE_EXCEEDS_WINDOW
    r = resume(admin_client, intent)
    assert r.status_code == 409 and r.json()["error"]["code"] == "REMOTE_WAIT_UNRESOLVED"
    j = job(settings, case)
    assert (j["state"], j["remote_wait_unresolved"], j["remote_not_before"]) == ("exhausted", True, None)
    with connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM submission_resumes WHERE intent_id = %s",
                            (intent["id"],)).fetchone()["n"] == 0


def test_workers_killed_after_their_lookup_still_spend_the_lookup_budget(client, settings, sandbox, erp, http, case):
    """Each lookup is authorized (a committed row in the window) before its request. Nine workers killed after the
    request, before writing its answer, use up the nine lookups: the tenth claim exhausts without calling."""
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)
    assert go(settings, erp).action == "retry_scheduled"            # uncertain: every later claim must look up
    for _ in range(policy.MAX_LOOKUPS):
        due(settings, case)
        _kill(settings, sandbox, "looked_up")
        expire_lease(settings, case)
    rows = lookups(settings, case)
    assert len(rows) == policy.MAX_LOOKUPS and all(r["classification"] is None for r in rows)   # none answered
    assert len({r["window_started_at"] for r in rows}) == 1
    final = Scripted(sandbox)
    r = go(settings, final)
    assert r.action == "exhausted" and r.detail["remote_outcome"] == "unknown"
    assert final.looked == [] and final.sent == []
    assert len(lookups(settings, case)) == policy.MAX_LOOKUPS
    assert destination(sandbox, intent["external_ref"])["orders"] == []


def test_a_late_created_answer_confirms_at_a_claim_after_the_deadline_without_another_request(client, settings,
                                                                                              sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    a = Paused(settings, fresh(sandbox), "sent")                    # the order is created; the answer is in hand
    expire_lease(settings, case)
    _kill(settings, sandbox, "claimed")                             # a reclaim takes the token over, then dies
    assert a.release().action == "stale"                            # recorded as evidence, applied = false
    expire_lease(settings, case)
    with connect(settings.database_url) as conn:
        assert submit_worker.remote_outcome(conn, str(intent["id"])) == "created"   # never "not_created"
    later = Env(clock=lambda: utc_now() + timedelta(seconds=policy.WINDOW_SECONDS + 60))
    b = Scripted(sandbox)
    r = go(settings, b, env=later)
    assert r.action == "submitted" and r.detail["confirmed_by"].startswith("outcome:")
    assert b.sent == [] and b.looked == [] and lookups(settings, case) == []
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    exactly_one_order(sandbox, intent, posts=1)


def test_the_remote_outcome_is_only_not_created_with_a_no_create_answer_for_every_attempt(client, settings, sandbox,
                                                                                         erp, http, case):
    intent = approve(client, settings, case, erp)
    with connect(settings.database_url) as conn:
        assert submit_worker.remote_outcome(conn, str(intent["id"])) == "not_dispatched"
    fault(http, intent, "temporary_429", retry_after=1)
    go(settings, erp)
    with connect(settings.database_url) as conn:
        assert submit_worker.remote_outcome(conn, str(intent["id"])) == "not_created"
    due(settings, case)
    _kill(settings, sandbox, "started")                              # an attempt with no answer at all
    with connect(settings.database_url) as conn:
        assert submit_worker.remote_outcome(conn, str(intent["id"])) == "unknown"
