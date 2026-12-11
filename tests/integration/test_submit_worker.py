"""The submission worker (RC1-748, ADR 0020) against real Postgres, S3 and the sandbox ERP: AT-01, AT-19, AT-25, AT-27
and the 748 half of AT-26, the bytes on the wire, every adapter class, pre-dispatch holds, reclaimed jobs and late
outcomes.

"No order" and "one order" are always read from the destination's own tables after the call settles, never from the
application's status. RC1-749 changed what follows an uncertain answer (a retry is scheduled, a reclaim reconciles);
the recovery itself is tested in test_submit_recovery.py.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import submit_worker
from harbor.db import connect
from harbor.erp import ErpAdapter, canonical_bytes, classify
from harbor.hashing import sha256_bytes
from harbor.identity import revision_refusal
from harbor.submission_jobs import claim
from harbor.worker import ResumeRefused, resume, work_one
from sandbox_erp.app import create_app as create_sandbox
from sandbox_erp.db import connect as sandbox_connect
from tests.integration.conftest import harbor_reset
from tests.integration.test_approval import (  # noqa: F401
    approvable,
    approver_settings,  # noqa: F401
    body_from,
    case,
    client,
    preview,
)
from tests.integration.test_corrections import Live, pick_pens
from tests.integration.test_sandbox_erp import ADMIN, API, admin, http, sandbox  # noqa: F401
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, stub  # noqa: F401  (autouse fixture)

REPO = Path(__file__).resolve().parent.parent.parent


class Recorder(ErpAdapter):
    """The real adapter, remembering exactly what it was asked to send."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent: list[tuple[bytes, str]] = []

    def send_order(self, body: bytes, key: str):
        self.sent.append((body, key))
        return super().send_order(body, key)


@pytest.fixture(autouse=True)
def fresh_dataset(settings, sandbox):
    """A fresh destination dataset per test, through a Harbor reset (RC1-774): stock and orders from earlier tests
    cannot decide this one. Autouse, so it runs before any case of the test is created in the new epoch."""
    return harbor_reset(settings, sandbox)


@pytest.fixture
def erp(sandbox, http):
    return Recorder("http://sandbox", API, client=TestClient(create_sandbox(sandbox)))


class SandboxLive(Live):
    """Live facts stamped as the sandbox's current dataset, so the approved command names a dataset it accepts."""

    def __init__(self, erp):
        super().__init__()
        self.dataset = erp.capabilities()["dataset"]

    def fetch(self, customer_id, skus):
        f = super().fetch(customer_id, skus)
        return dataclasses.replace(f, source="erp", detail={"dataset": self.dataset, "reference_version": "v1"})


def approve(client, settings, case_id, erp) -> dict:
    approvable(client, settings, case_id, SandboxLive(erp))
    r = client.post(f"/api/cases/{case_id}/approve", json=body_from(preview(client, case_id)))
    assert r.status_code == 201, r.text
    return intent_of(settings, case_id)


def intent_of(settings, case_id) -> dict:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM submission_intents WHERE case_id = %s", (case_id,)).fetchone()


def state(settings, case_id) -> dict:
    with connect(settings.database_url) as conn:
        case = conn.execute("SELECT status FROM cases WHERE id = %s", (case_id,)).fetchone()
        intent = conn.execute("SELECT id, status, no_create_proof FROM submission_intents WHERE case_id = %s",
                              (case_id,)).fetchone()
        job = conn.execute("SELECT id, state, hold_reason, not_before, attempts FROM jobs "
                           "WHERE case_id = %s AND kind = 'submit'", (case_id,)).fetchone()
        attempts = conn.execute("SELECT * FROM submission_attempts WHERE intent_id = %s ORDER BY attempt_no",
                                (intent["id"],)).fetchall()
        outcomes = conn.execute("SELECT o.* FROM submission_attempt_outcomes o JOIN submission_attempts a "
                                "ON a.id = o.attempt_id WHERE a.intent_id = %s ORDER BY a.attempt_no",
                                (intent["id"],)).fetchall()
        events = [(e["from_status"], e["to_status"], e["reason"], e["ref"]) for e in conn.execute(
            "SELECT * FROM case_events WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()]
    return {"case": case["status"], "intent": intent["status"], "proof": intent["no_create_proof"], "job": job,
            "attempts": attempts, "outcomes": outcomes, "events": events}


def destination(sandbox, external_ref) -> dict:
    """The destination's truth for one external reference."""
    with sandbox_connect(sandbox.database_url) as conn:
        orders = conn.execute("SELECT id, payload, payload_sha256 FROM orders WHERE external_ref = %s",
                              (external_ref,)).fetchall()
        reserved = conn.execute("SELECT coalesce(sum(r.base_quantity), 0) AS n FROM reservations r JOIN orders o "
                                "ON o.id = r.order_id WHERE o.external_ref = %s", (external_ref,)).fetchone()["n"]
        received = conn.execute("SELECT idempotency_key, body_sha256 FROM received_requests WHERE external_ref = %s "
                                "ORDER BY id", (external_ref,)).fetchall()
    return {"orders": orders, "reserved": reserved, "received": received}


def run(settings, erp, hook=submit_worker._noop):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        return submit_worker.work_one(conn, erp, hook)


def conflicts(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM submission_conflicts WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


def lookups(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn:
        # Every authorized lookup, with its answer when one was recorded (NULLs: the worker died after authorizing).
        return conn.execute("SELECT l.*, o.classification, o.http_status, o.detail, o.response, o.response_raw, "
                            "o.receipt_problems, o.verified, o.order_id, o.applied, o.finished_at "
                            "FROM submission_lookups l JOIN submission_intents i ON i.id = l.intent_id "
                            "LEFT JOIN submission_lookup_outcomes o ON o.lookup_id = l.id "
                            "WHERE i.case_id = %s ORDER BY l.id", (case_id,)).fetchall()


def expire_lease(settings, case_id):
    """Test-only: let the lease run out now instead of in LEASE_SECONDS."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET lease_until = now() - interval '1 second' WHERE case_id = %s AND kind = 'submit'",
                     (case_id,))


def fault(http, intent, kind, **params):
    admin(http, "/admin/faults", kind=kind, external_ref=intent["external_ref"], params=params)


def stock(sandbox, skus) -> dict:
    with sandbox_connect(sandbox.database_url) as conn:
        return {r["sku"]: (r["on_hand"], r["reserved"]) for r in conn.execute(
            "SELECT s.sku, s.on_hand, s.reserved FROM stock s JOIN datasets d ON d.id = s.dataset "
            "WHERE d.retired_at IS NULL AND s.sku = ANY(%s)", (list(skus),)).fetchall()}


def skus_of(intent) -> list[str]:
    return [ln["sku"] for ln in intent["command"]["lines"]]


# --- AT-01: the approved command, once, byte for byte -----------------------------------------------------------------

def test_an_approved_order_is_sent_as_the_stored_bytes_and_confirmed_by_its_receipt(client, settings, sandbox, erp,
                                                                                      case):
    intent = approve(client, settings, case, erp)
    result = run(settings, erp)
    assert result.action == "submitted", result

    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    assert [e[:2] for e in s["events"][-3:]] == [("draft_ready", "approved"), ("approved", "submitting"),
                                                 ("submitting", "submitted")]
    [attempt], [outcome] = s["attempts"], s["outcomes"]
    assert outcome["classification"] == "CREATED" and outcome["verified"] and outcome["applied"]
    assert outcome["receipt_problems"] == [] and outcome["fencing_token"] == attempt["fencing_token"]

    # The bytes: what the adapter sent, what was stored, what the destination received and hashed.
    [(body, key)] = erp.sent
    stored_sha = intent["command_sha256"].strip()
    assert key == intent["idempotency_key"] == attempt["idempotency_key"]
    assert body == canonical_bytes(intent["command"])
    assert sha256_bytes(body) == stored_sha == attempt["body_sha256"].strip()
    truth = destination(sandbox, intent["external_ref"])
    [order] = truth["orders"]
    assert [(r["idempotency_key"], r["body_sha256"].strip()) for r in truth["received"]] == [(key, stored_sha)]
    assert order["payload_sha256"].strip() == stored_sha and order["payload"] == intent["command"]
    assert order["id"] == outcome["order_id"]
    assert truth["reserved"] == sum(ln["base_quantity"] for ln in intent["command"]["lines"])


def test_the_worker_loop_takes_submit_jobs_only_with_a_destination(client, settings, store, sandbox, erp, case):
    approve(client, settings, case, erp)
    assert work_one(settings, store, stub(), BUDGET, SNAPSHOT) is False      # no destination: the job is not touched
    assert state(settings, case)["job"]["state"] == "queued" and erp.sent == []
    assert work_one(settings, store, stub(), BUDGET, SNAPSHOT, orders=erp) is True
    assert state(settings, case)["case"] == "submitted"


# --- AT-25: a business rejection with the no-create guarantee ---------------------------------------------------------

@pytest.mark.parametrize("kind", ["reject_before_create", "change_price", "change_stock"])
def test_a_rejection_closes_the_intent_with_its_proof_and_reserves_nothing(client, settings, sandbox, erp, http, case,
                                                                           kind):
    intent = approve(client, settings, case, erp)
    sku = skus_of(intent)[0]
    params = {"reject_before_create": {}, "change_price": {"sku": sku, "unit_price": "99.99"},
              "change_stock": {"sku": sku, "on_hand": 0}}[kind]
    fault(http, intent, kind, **params)
    before = stock(sandbox, skus_of(intent))
    assert run(settings, erp).action == "rejected"

    s = state(settings, case)
    # RC1-767: the same transaction invalidates the approval and reopens review (test_reopen.py covers the rest).
    assert (s["case"], s["intent"], s["job"]["state"]) == ("draft_ready", "rejected_no_create", "done")
    assert [e[:2] for e in s["events"][-2:]] == [("submitting", "submission_rejected"),
                                                 ("submission_rejected", "draft_ready")]
    assert s["proof"]["classification"] == "REJECTED" and s["proof"]["no_order_created"] is True
    assert s["proof"]["no_stock_reserved"] is True and s["proof"]["attempt_id"] == s["attempts"][0]["id"]
    truth = destination(sandbox, intent["external_ref"])
    assert truth["orders"] == [] and truth["reserved"] == 0
    after = stock(sandbox, skus_of(intent))
    assert {k: v[1] for k, v in after.items()} == {k: v[1] for k, v in before.items()}   # no reservation moved
    assert revision_refusal("submission_rejected").code == "REOPEN_REQUIRES_PROOF"      # only a blocked case stays


# --- AT-27: HTTP success with the wrong content -----------------------------------------------------------------------

@pytest.mark.parametrize("mutation", ["subtotal", "drop_line", "quantity", "payload_sha256"])
def test_a_receipt_that_does_not_match_holds_the_case_and_never_marks_it_submitted(client, settings, sandbox, erp,
                                                                                   http, case, mutation, caplog):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "mismatched_receipt", mutation=mutation)
    result = run(settings, erp)
    assert result.action == "held" and result.detail["reason"] == "RECEIPT_MISMATCH"

    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submission_hold", "outcome_unknown")
    assert (s["job"]["state"], s["job"]["hold_reason"]) == ("held", "RECEIPT_MISMATCH")
    assert "submitted" not in [e[1] for e in s["events"]]
    [outcome] = s["outcomes"]
    assert outcome["classification"] == "CREATED" and not outcome["verified"] and outcome["receipt_problems"]
    assert any("ALERT receipt mismatch" in r.message for r in caplog.records)
    # The destination does hold one order; the application only refuses to call it the approved one.
    assert len(destination(sandbox, intent["external_ref"])["orders"]) == 1
    assert revision_refusal(s["case"]).code == "CASE_FROZEN"


# --- THROTTLED, UNKNOWN, CONFLICT -------------------------------------------------------------------------------------

def test_a_throttle_schedules_a_retry_without_calling_the_outcome_unknown(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "temporary_429", retry_after=7)
    result = run(settings, erp)
    assert result.action == "retry_scheduled" and result.detail["retry_after"] == 7

    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submitting", "dispatching")       # nothing claims the outcome is unknown
    assert (s["job"]["state"], s["job"]["hold_reason"]) == ("retry_scheduled", "THROTTLED")
    with psycopg.connect(settings.database_url) as conn:
        wait = conn.execute("SELECT extract(epoch FROM not_before - now()) FROM jobs WHERE id = %s",
                            (s["job"]["id"],)).fetchone()[0]
    assert 5 < wait <= 7
    [outcome] = s["outcomes"]
    assert outcome["classification"] == "THROTTLED" and float(outcome["retry_after"]) == 7
    assert destination(sandbox, intent["external_ref"])["orders"] == []
    assert run(settings, erp) is None                                       # not claimable before not_before


def test_a_5xx_is_an_unknown_outcome_even_though_nothing_was_created(client, settings, sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "transient_5xx", status=503)
    assert run(settings, erp).action == "retry_scheduled"
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"], s["job"]["hold_reason"]) == (
        "outcome_unknown", "outcome_unknown", "retry_scheduled", "OUTCOME_UNKNOWN")
    assert destination(sandbox, intent["external_ref"])["orders"] == []   # no order, yet nothing inferred from that
    assert s["proof"] is None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def remote(sandbox):
    """The sandbox over a real socket, so a client timeout is a real timeout."""
    port = _free_port()
    env = {**os.environ, "SANDBOX_DATABASE_URL": sandbox.database_url, "SANDBOX_API_TOKEN": API,
           "SANDBOX_ADMIN_TOKEN": ADMIN, "SANDBOX_FAULTS_ENABLED": "1"}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "sandbox_erp.app:create_app",
                               "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"], cwd=REPO, env=env)
    deadline = time.monotonic() + 20
    while True:
        try:
            httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1)
            break
        except httpx.TransportError:
            assert time.monotonic() < deadline, "sandbox did not start"
            time.sleep(0.2)
    yield Recorder(f"http://127.0.0.1:{port}", API, timeout=1.5)
    server.terminate()
    server.wait(10)


def test_a_dropped_response_after_commit_is_unknown_and_never_submitted(client, settings, sandbox, erp, http, case,
                                                                        remote):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "drop_response_after_commit", hold_seconds=4)
    result = run(settings, remote)
    assert result.action == "retry_scheduled" and result.detail["detail"].startswith("timeout")
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("outcome_unknown", "outcome_unknown")
    assert len(destination(sandbox, intent["external_ref"])["orders"]) == 1   # it did commit (AT-20 reconciles it)


def test_an_order_under_another_key_holds_the_case_and_keeps_the_reservation(client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    other = erp.send_order(canonical_bytes(intent["command"]), f"someone-else-{uuid.uuid4()}")
    assert other.kind == "CREATED"
    result = run(settings, erp)
    assert result.detail["reason"] == "CONFLICT:EXTERNAL_REFERENCE_EXISTS"
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submission_hold", "outcome_unknown")    # never released, never submitted
    assert len(destination(sandbox, intent["external_ref"])["orders"]) == 1      # still one order for the PO


def test_a_retired_dataset_holds_the_case(client, settings, sandbox, erp, http, case):
    approve(client, settings, case, erp)
    admin(http, "/admin/reset")
    assert run(settings, erp).detail["reason"] == "CONFLICT:DATASET_RETIRED"
    assert state(settings, case)["case"] == "submission_hold"


class Canned(ErpAdapter):
    """A destination that answers with fixed bytes: shapes the sandbox never sends."""

    def __init__(self, status, content, retry_after=None):
        self.answer = (status, content, retry_after)

    def send_order(self, body, key):
        return classify(*self.answer)


@pytest.mark.parametrize(("status", "content", "action", "intent_status", "case_status"), [
    (400, b'{"error": {"code": "INVALID_REQUEST", "no_order_created": true}}', "held", "outcome_unknown",
     "submission_hold"),
    (200, b'["not", "an", "object"]', "retry_scheduled", "outcome_unknown", "outcome_unknown"),
    (200, b'{"rejected": true, "no_order_created": true}', "retry_scheduled", "outcome_unknown", "outcome_unknown"),
    (422, b'{"rejected": true, "no_order_created": true, "no_stock_reserved": "yes"}', "retry_scheduled",
     "outcome_unknown", "outcome_unknown"),
    (200, b'{"order_id": "SO-1", "lines": "garbage", "subtotal": "abc"}', "held", "outcome_unknown",
     "submission_hold"),
])
def test_unusual_answers_map_to_hold_or_unknown_and_never_release_the_intent(client, settings, sandbox, erp, case,
                                                                             status, content, action, intent_status,
                                                                             case_status):
    approve(client, settings, case, erp)
    assert run(settings, Canned(status, content)).action == action
    s = state(settings, case)
    assert (s["intent"], s["case"]) == (intent_status, case_status) and s["proof"] is None


# --- holds before dispatch: nothing sent ------------------------------------------------------------------------------

def _tamper_command(settings, case_id):
    """Test-only: change a stored command under the immutability trigger, in one transaction."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("ALTER TABLE submission_intents DISABLE TRIGGER submission_intents_guard")
        conn.execute("UPDATE submission_intents SET command = jsonb_set(command, '{subtotal}', '\"0.01\"') "
                     "WHERE case_id = %s", (case_id,))
        conn.execute("ALTER TABLE submission_intents ENABLE TRIGGER submission_intents_guard")


def test_a_command_that_no_longer_hashes_to_its_approval_is_never_sent(client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    _tamper_command(settings, case)
    result = run(settings, erp)
    assert result.detail["reason"] == "COMMAND_HASH_MISMATCH" and result.detail["dispatched"] is False
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submission_hold", "pending", "held")
    assert s["attempts"] == [] and erp.sent == []
    assert s["events"][-1][:2] == ("approved", "submission_hold") and s["events"][-1][3]["dispatched"] is False
    assert destination(sandbox, intent["external_ref"])["received"] == []


def test_too_many_claims_before_any_attempt_hold_without_sending(client, settings, sandbox, erp, case):
    approve(client, settings, case, erp)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET window_claims = %s WHERE case_id = %s AND kind = 'submit'",
                     (submit_worker.MAX_CLAIMS, case))
    assert run(settings, erp).detail["reason"] == "WORKER_LOST_BEFORE_DISPATCH"
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submission_hold", "pending") and s["attempts"] == [] and erp.sent == []


# --- crashes (SIGKILL) and reclaimed jobs -----------------------------------------------------------------------------

def _kill(settings, sandbox, point):
    cfg = {"database_url": settings.database_url, "sandbox": sandbox.__dict__, "kill_at": point}
    out = subprocess.run([sys.executable, "-m", "tests.integration.submit_child", json.dumps(cfg)], cwd=REPO,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == -9, out.stderr


def test_at19_killed_after_claim_before_dispatch_then_a_fresh_worker_submits_once(client, settings, sandbox, erp,
                                                                                  case):
    intent = approve(client, settings, case, erp)
    _kill(settings, sandbox, "claimed")
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"], s["attempts"]) == ("approved", "pending", "running", [])
    assert run(settings, erp) is None                    # the lease still holds
    expire_lease(settings, case)
    assert run(settings, erp).action == "submitted"
    s = state(settings, case)
    assert [a["attempt_no"] for a in s["attempts"]] == [1] and s["job"]["attempts"] == 2
    truth = destination(sandbox, intent["external_ref"])
    assert len(truth["orders"]) == 1 and len(truth["received"]) == 1
    assert truth["orders"][0]["payload"] == intent["command"]


@pytest.mark.parametrize(("point", "received_before", "posts", "confirmed_by"), [
    ("started", 0, 1, "outcome"),   # nothing reached the destination: the lookup misses, the same key creates it
    ("sent", 1, 0, "lookup"),       # AT-21: the destination committed: the lookup finds it, no second POST
])
def test_killed_after_the_attempt_started_is_reconciled_with_the_same_key(client, settings, sandbox, erp, case, point,
                                                                          received_before, posts, confirmed_by):
    """An attempt row proves the dispatch was authorized, not that it happened. The reclaimed job looks the order up
    first and sends the same key and bytes only when it is not visible."""
    intent = approve(client, settings, case, erp)
    _kill(settings, sandbox, point)
    assert state(settings, case)["intent"] == "dispatching"
    assert len(destination(sandbox, intent["external_ref"])["received"]) == received_before
    expire_lease(settings, case)
    result = run(settings, erp)
    assert result.action == "submitted" and result.detail["confirmed_by"].startswith(confirmed_by)
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    assert len(erp.sent) == posts and {k for _, k in erp.sent} <= {intent["idempotency_key"]}
    truth = destination(sandbox, intent["external_ref"])
    assert len(truth["orders"]) == 1 and len(truth["received"]) == 1
    assert {r["idempotency_key"] for r in truth["received"]} == {intent["idempotency_key"]}


# --- the original worker returns late (AT-22's local half) ------------------------------------------------------------

def _late_worker(settings, erp, case_id, gate):
    """Run a worker that stops after the destination answered, until `gate` opens. Returns (thread, results)."""
    reached, results = threading.Event(), []

    def hook(point):
        if point == "sent":
            reached.set()
            assert gate.wait(30)

    t = threading.Thread(target=lambda: results.append(run(settings, erp, hook)))
    t.start()
    assert reached.wait(30)
    return t, results


def test_a_late_outcome_after_another_worker_confirmed_is_kept_and_agrees(client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    gate = threading.Event()
    t, results = _late_worker(settings, erp, case, gate)
    expire_lease(settings, case)
    second = Recorder("http://sandbox", API, client=TestClient(create_sandbox(sandbox)))
    taken = run(settings, second)                      # the reclaim: the lookup finds the order, no POST
    assert taken.action == "submitted" and taken.detail["confirmed_by"].startswith("lookup:")
    gate.set()
    t.join(30)
    assert results[0].action == "stale" and results[0].detail["classification"] == "CREATED"

    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    [outcome] = s["outcomes"]
    assert outcome["classification"] == "CREATED" and outcome["applied"] is False and outcome["verified"]
    assert outcome["fencing_token"] == s["attempts"][0]["fencing_token"] < s["job"]["attempts"] + 1
    assert second.sent == [] and len(destination(sandbox, intent["external_ref"])["received"]) == 1
    assert conflicts(settings, case) == []             # the late receipt agrees with the lookup


def test_a_reclaim_that_finds_a_late_outcome_already_recorded_decides_from_it(client, settings,
                                                                                            sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    gate = threading.Event()
    t, results = _late_worker(settings, erp, case, gate)
    expire_lease(settings, case)
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        reclaimed = claim(conn)                        # the new owner has claimed but not yet looked
        assert reclaimed is not None
        gate.set()
        t.join(30)
        assert results[0].action == "stale"            # the late answer lands first, as evidence
        second = Recorder("http://sandbox", API, client=TestClient(create_sandbox(sandbox)))
        taken = submit_worker.process(conn, second, reclaimed)
    # The late receipt is evidence: verified against this intent's hash and dataset when recorded, it confirms.
    s = state(settings, case)
    assert taken.action == "submitted" and taken.detail["confirmed_by"] == f"outcome:{s['attempts'][0]['id']}"
    assert (s["case"], s["intent"]) == ("submitted", "confirmed")
    assert len(s["outcomes"]) == 1 and s["outcomes"][0]["applied"] is False and second.sent == []
    assert lookups(settings, case) == []                # decided from persisted evidence: no lookup, no POST
    assert len(destination(sandbox, intent["external_ref"])["orders"]) == 1


# --- evidence is append-only and written once -------------------------------------------------------------------------

def test_an_outcome_is_written_once_bound_to_its_attempt_and_token(client, settings, sandbox, erp, case):
    approve(client, settings, case, erp)
    run(settings, erp)
    s = state(settings, case)
    [attempt], [outcome] = s["attempts"], s["outcomes"]
    row = {k: outcome[k] for k in ("classification", "http_status", "replayed", "retry_after", "detail", "response",
                                   "response_raw", "receipt_problems", "verified", "order_id", "checked_sha256",
                                   "checked_dataset", "retry_after_problem", "retry_until")}
    with connect(settings.database_url) as conn:
        assert submit_worker.record_outcome(conn, attempt["id"], attempt["fencing_token"], row, applied=False) is False
        with pytest.raises(RuntimeError, match="never overwritten"):
            submit_worker.record_outcome(conn, attempt["id"], attempt["fencing_token"],
                                         {**row, "classification": "UNKNOWN", "verified": False}, applied=False)
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE submission_attempt_outcomes SET applied = false WHERE attempt_id = %s", (attempt["id"],))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM submission_attempts WHERE id = %s", (attempt["id"],))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO submission_attempts (intent_id, attempt_no, job_id, fencing_token, idempotency_key, "
                     "command_sha256, body_sha256) SELECT intent_id, 2, job_id, fencing_token + 1, 'another-key-1', "
                     "command_sha256, body_sha256 FROM submission_attempts WHERE id = %s", (attempt["id"],))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("INSERT INTO submission_attempt_outcomes (attempt_id, fencing_token, classification, replayed, "
                     "verified, applied) VALUES (%s, %s, 'UNKNOWN', false, false, false)",
                     (attempt["id"] + 10_000, attempt["fencing_token"]))


# --- the freeze -------------------------------------------------------------------------------------------------------

def test_a_submission_hold_is_frozen_keeps_its_po_and_has_no_extraction_resume(client, settings, sandbox, erp, http,
                                                                               case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "mismatched_receipt", mutation="subtotal")
    run(settings, erp)
    assert state(settings, case)["case"] == "submission_hold"
    r = client.post(f"/api/cases/{case}/revisions", json={"revision": 3, "corrections": [pick_pens()]})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "CASE_FROZEN")
    with pytest.raises(ResumeRefused):
        resume(settings.database_url, case)
    with psycopg.connect(settings.database_url) as conn:
        open_ = conn.execute("SELECT count(*) FROM submission_intents WHERE case_id = %s AND status <> "
                             "'rejected_no_create'", (case,)).fetchone()[0]
        edges = conn.execute("SELECT to_status FROM case_transitions WHERE from_status = 'submission_hold'").fetchall()
    assert open_ == 1                          # the PO stays reserved
    # Never back to extraction. `submitted` only with a resolution confirming the intent (RC1-777, migration 0018).
    assert {e[0] for e in edges} == {"approved", "submitting", "outcome_unknown", "submitted"}
    again = client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case)))
    assert again.status_code == 200 and again.json()["outcome"] == "already_approved"  # same approver, no new intent


def test_status_changes_still_go_only_through_the_transition_path(settings, client, sandbox, erp, case):
    approve(client, settings, case, erp)
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE cases SET status = 'submitting' WHERE id = %s", (case,))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE submission_intents SET status = 'confirmed' WHERE case_id = %s", (case,))


# --- hostile answers: recorded, held, and kept out of the logs (review of 225d000) ------------------------------------

SECRET = "PLANTED-SECRET-7f3a9c"


def receipt_for(intent) -> dict:
    """A receipt that would verify against this intent, for a Canned destination to mutate."""
    cmd = intent["command"]
    return {"order_id": "SO-900001", "dataset": cmd["dataset"], "external_ref": cmd["external_ref"],
            "customer_id": cmd["customer_id"], "payload_sha256": intent["command_sha256"].strip(), "accepted": cmd,
            "committed_at": "2026-12-09T12:00:00+00:00", "currency": cmd["currency"], "subtotal": cmd["subtotal"],
            "lines": [{"line_no": n, **{k: ln[k] for k in ("line_ref", "sku", "unit", "quantity", "base_quantity",
                                                           "price_unit", "unit_price", "amount")}}
                      for n, ln in enumerate(cmd["lines"], 1)]}


def outcome_of(settings, case_id) -> dict:
    [row] = state(settings, case_id)["outcomes"]
    return row


def test_a_canned_receipt_that_matches_is_submitted(client, settings, sandbox, erp, case):
    """Control for the hostile cases below: the same Canned path confirms a faithful receipt."""
    intent = approve(client, settings, case, erp)
    assert run(settings, Canned(201, json.dumps(receipt_for(intent)).encode())).action == "submitted"


@pytest.mark.parametrize("token", ["1e400", "-1e400", "NaN", "Infinity"])
def test_a_non_finite_number_in_a_receipt_is_recorded_and_the_case_held(client, settings, sandbox, erp, case, token):
    intent = approve(client, settings, case, erp)
    text = json.dumps(receipt_for(intent))
    marker = f'"subtotal": "{intent["command"]["subtotal"]}"'
    assert text.count(marker) == 2                                   # the receipt's and the accepted payload's
    text = text.replace(marker, f'"subtotal": {token}')
    result = run(settings, Canned(201, text.encode()))
    assert result.action == "held" and result.detail["reason"] == "RECEIPT_MISMATCH"
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submission_hold", "outcome_unknown", "held")
    row = outcome_of(settings, case)
    assert row["classification"] == "CREATED" and row["applied"] and not row["verified"]
    assert token in row["response_raw"] and "non-finite" in row["detail"]
    assert row["response"]["accepted"]["subtotal"] == "<non-finite number>"
    assert any("subtotal" in p for p in row["receipt_problems"])


def test_nul_characters_and_unparseable_bodies_are_stored_not_fatal(client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    body = receipt_for(intent)
    body["customer_id"] = "CUS\u00001001"
    assert run(settings, Canned(201, json.dumps(body).encode())).detail["reason"] == "RECEIPT_MISMATCH"
    row = outcome_of(settings, case)
    assert row["response"]["customer_id"] == "CUS�1001" and "\\u0000" in row["response_raw"]


def test_a_deeply_nested_or_invalid_utf8_body_is_unknown_with_its_raw_text(client, settings, sandbox, erp, case):
    approve(client, settings, case, erp)
    assert run(settings, Canned(201, b"[" * 100_000 + b"]" * 100_000)).action == "retry_scheduled"
    row = outcome_of(settings, case)
    assert row["classification"] == "UNKNOWN" and row["response"] is None and len(row["response_raw"]) == 65_536


@pytest.mark.parametrize(("value", "detail", "problem", "wait"), [
    ("1e300", "Retry-After above 86400 s", "TOO_LONG", None),            # no timestamp holds it: unresolved
    ("86401", "Retry-After above 86400 s", "TOO_LONG", 86_401),
    ("172800", "Retry-After above 86400 s", "TOO_LONG", 172_800),         # two days stays two days
    ("Fri, 31 Dec 9999 23:59:59 GMT", "Retry-After above 86400 s", "TOO_LONG", "9999-12-31"),
    ("inf", "Retry-After above 86400 s", "TOO_LONG", None),
    ("nan", "Retry-After unusable", "UNUSABLE", None),
])
def test_an_unrepresentable_retry_after_never_reaches_interval_arithmetic(client, settings, sandbox, erp, case,
                                                                          value, detail, problem, wait):
    """A wait longer than the window (or than the adapter accepts) exhausts the budget now and keeps the destination's
    actual deadline, never shortened; one no timestamp can hold is kept as an unresolved wait. An unusable value falls
    back to backoff."""
    approve(client, settings, case, erp)
    throttle = json.dumps({"error": {"code": "THROTTLED", "no_order_created": True}}).encode()
    result = run(settings, Canned(429, throttle, value))
    s = state(settings, case)
    row = outcome_of(settings, case)
    assert row["classification"] == "THROTTLED" and row["retry_after"] is None and row["detail"] == detail
    assert row["retry_after_problem"] == problem
    if problem == "TOO_LONG":
        assert result.action == "exhausted" and result.detail["reason"] == "THROTTLE_EXCEEDS_WINDOW"
        assert result.detail["remote_outcome"] == "not_created"
        assert (s["case"], s["intent"], s["job"]["state"]) == ("submission_hold", "dispatching", "exhausted")
        with psycopg.connect(settings.database_url) as conn:
            left, until, unresolved = conn.execute(
                "SELECT extract(epoch FROM remote_not_before - now()), remote_not_before, remote_wait_unresolved "
                "FROM jobs WHERE id = %s", (s["job"]["id"],)).fetchone()
        if wait is None:
            assert unresolved and until is None and row["retry_until"] is None
        elif isinstance(wait, str):
            assert not unresolved and until.date().isoformat() == wait
        else:
            assert not unresolved and wait - 60 < left <= wait   # the destination's deadline, not a day
    else:
        assert result.action == "retry_scheduled" and result.detail["retry_after"] is None
        assert (s["case"], s["intent"], s["job"]["state"]) == ("submitting", "dispatching", "retry_scheduled")
        assert s["job"]["not_before"] is not None


def _planted_receipt(intent) -> bytes:
    body = receipt_for(intent)
    body["customer_id"] = f"CUS-{SECRET}"
    body["committed_at"] = SECRET
    body["lines"][0]["sku"] = SECRET
    body["lines"].append({"line_no": 99, "line_ref": SECRET, "sku": SECRET})
    return json.dumps(body).encode()


def _planted_rejection() -> bytes:
    return json.dumps({"rejected": True, "no_order_created": True, "no_stock_reserved": True, "reasons": [
        {"code": SECRET, "field": SECRET, "expected": SECRET, "received": SECRET},
        {"code": "PRICE_CHANGED", "field": "lines[L1].unit_price", "expected": SECRET, "received": "9.60"}]}).encode()


@pytest.mark.parametrize(("name", "answer", "action"), [
    ("receipt mismatch", lambda i: Canned(201, _planted_receipt(i)), "held"),
    ("rejection", lambda i: Canned(422, _planted_rejection()), "rejected"),
    ("conflict code", lambda i: Canned(409, json.dumps({"error": {"code": SECRET.lower(), "message": SECRET,
                                                                  "no_order_created": True}}).encode()), "held"),
    ("retry-after", lambda i: Canned(429, json.dumps({"error": {"message": SECRET, "no_order_created": True}})
                                     .encode(), SECRET), "retry_scheduled"),
    ("unknown", lambda i: Canned(503, json.dumps({"error": {"code": f"X-{SECRET}", "message": SECRET}}).encode()),
     "retry_scheduled"),
])
def test_values_the_destination_sent_never_reach_the_logs(client, settings, sandbox, erp, case, caplog, name, answer,
                                                          action):
    intent = approve(client, settings, case, erp)
    caplog.set_level("DEBUG")
    result = run(settings, answer(intent))
    assert result.action == action
    assert SECRET not in caplog.text and SECRET.lower() not in caplog.text
    assert SECRET not in json.dumps(result.detail)
    s = state(settings, case)
    assert SECRET not in json.dumps([e for e in s["events"]], default=str)            # case events: codes only
    assert SECRET not in (s["job"]["hold_reason"] or "")
    row = outcome_of(settings, case)
    assert SECRET in json.dumps(row["response"]) + (row["response_raw"] or "")      # the evidence is kept, protected
    if name == "receipt mismatch":
        assert any("ALERT receipt mismatch" in r.message for r in caplog.records)
        assert SECRET in json.dumps(row["receipt_problems"])
        assert "LINE_UNEXPECTED" in result.detail["codes"] and "MISMATCH:customer_id" in result.detail["codes"]
    if name == "rejection":
        assert result.detail["reasons"] == ["UNRECOGNIZED", "PRICE_CHANGED"]
        assert SECRET in json.dumps(s["proof"])


# --- surrogates and code-shaped secrets (review of 92fc9bd) ----------------------------------------------------------

def _with_surrogates(intent, field=None) -> bytes:
    body = receipt_for(intent)
    if field:
        body[field] = "SURROGATE_MARK"
    text = json.dumps(body)
    text = text.replace('"SURROGATE_MARK"', '"\\ud800"')
    return (text[:-1] + ', "message": "\\ud800", "\\udfff": "x"}').encode()


@pytest.mark.parametrize(("field", "action", "case_status"), [
    (None, "submitted", "submitted"),                 # every compared field intact: the receipt still verifies
    ("customer_id", "held", "submission_hold"),       # a compared field damaged: never confirmed
])
def test_unpaired_surrogates_are_persisted_with_the_raw_evidence(client, settings, sandbox, erp, case, field, action,
                                                                 case_status):
    intent = approve(client, settings, case, erp)
    result = run(settings, Canned(201, _with_surrogates(intent, field)))
    assert result.action == action
    assert state(settings, case)["case"] == case_status
    row = outcome_of(settings, case)
    assert row["applied"] and row["response"]["message"] == "\ufffd" and row["response"]["\ufffd"] == "x"
    assert "\\ud800" in row["response_raw"] and "unstorable" in row["detail"]


def test_a_surrogate_in_an_error_body_is_persisted(client, settings, sandbox, erp, case):
    approve(client, settings, case, erp)
    body = b'{"error": {"code": "EXTERNAL_REFERENCE_EXISTS", "message": "\\ud800", "no_order_created": true}}'
    assert run(settings, Canned(409, body)).detail["reason"].startswith("CONFLICT:EXTERNAL_REFERENCE_EXISTS")
    row = outcome_of(settings, case)
    assert row["classification"] == "CONFLICT" and row["response_raw"] is not None


CODE_SECRET = "CUSTOMER_SECRET_123456"     # code-shaped: uppercase, digits, underscores


@pytest.mark.parametrize(("name", "answer", "action"), [
    ("rejection", lambda: Canned(422, json.dumps({"rejected": True, "no_order_created": True,
                                                  "no_stock_reserved": True, "reasons": [
                                                      {"code": CODE_SECRET}, {"code": "PRICE_CHANGED"}]}).encode()),
     "rejected"),
    ("conflict", lambda: Canned(409, json.dumps({"error": {"code": CODE_SECRET, "no_order_created": True}}).encode()),
     "held"),
    ("invalid", lambda: Canned(400, json.dumps({"error": {"code": CODE_SECRET, "no_order_created": True}}).encode()),
     "held"),
    ("unknown", lambda: Canned(503, json.dumps({"error": {"code": CODE_SECRET}}).encode()), "retry_scheduled"),
])
def test_a_code_shaped_secret_never_reaches_logs_results_or_events(client, settings, sandbox, erp, case, caplog, name,
                                                                   answer, action):
    approve(client, settings, case, erp)
    caplog.set_level("DEBUG")
    result = run(settings, answer())
    assert result.action == action
    s = state(settings, case)
    assert CODE_SECRET not in caplog.text and CODE_SECRET not in json.dumps(result.detail)
    assert CODE_SECRET not in json.dumps(s["events"], default=str)
    assert CODE_SECRET not in (s["job"]["hold_reason"] or "")
    assert CODE_SECRET not in (outcome_of(settings, case)["detail"] or "")
    assert CODE_SECRET in json.dumps(outcome_of(settings, case)["response"])     # kept only as protected evidence
    if name == "rejection":
        assert result.detail["reasons"] == ["UNRECOGNIZED", "PRICE_CHANGED"]
    if name in ("conflict", "invalid"):
        assert s["job"]["hold_reason"] == f"{name.upper()}:UNRECOGNIZED"
