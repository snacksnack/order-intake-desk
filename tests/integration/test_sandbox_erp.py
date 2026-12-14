"""Sandbox ERP contract (PRD section 12, RC1-748) against its own real Postgres, through the application's adapter.

Payloads are built with the application's harbor.money arithmetic; the sandbox checks them with its own. Every
accepted order therefore also cross-checks the two implementations.
"""

import contextlib
import dataclasses
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor.erp import ErpAdapter, verify_receipt
from harbor.money import format_amount, format_price, line_amount, subtotal
from harbor.reference import load_reference
from sandbox_erp.app import create_app
from sandbox_erp.db import connect, migrate
from sandbox_erp.seed import _insert_dataset, sandbox_id, seed_named, seed_new_dataset
from sandbox_erp.settings import SandboxSettings
from tests.integration.conftest import drop_sandbox_database, new_sandbox_database

REPO = Path(__file__).resolve().parent.parent.parent
REF = load_reference()
API, ADMIN = "test-service-token", "test-admin-token"


@pytest.fixture(scope="module")
def sandbox(sandbox_template):
    url = new_sandbox_database(sandbox_template)   # migrated, with the session's sandbox identity
    migrate(url)
    with connect(url, autocommit=True) as conn:
        seed_new_dataset(conn)
    yield SandboxSettings(database_url=url, api_token=API, admin_token=ADMIN, faults_enabled=True)
    drop_sandbox_database(url)


@pytest.fixture(scope="module")
def http(sandbox):
    return TestClient(create_app(sandbox))


@pytest.fixture(scope="module")
def erp(sandbox):
    return ErpAdapter("http://sandbox", API, client=TestClient(create_app(sandbox)))   # its own client: it sets a token


def admin(http, path, **body):
    r = http.post(path, json=body, headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200, r.text
    return r.json()


def dataset(erp) -> str:
    return erp.capabilities()["dataset"]


def make_payload(erp, lines, customer="CUS-1001", ref=None) -> dict:
    """lines: [(sku, unit, quantity)] -> a contract payload priced from the sandbox's current price list."""
    prices = {p["sku"]: p for p in erp.prices(customer)["prices"]}
    out = []
    for n, (sku, unit, qty) in enumerate(lines, 1):
        product = REF.product(sku)
        base = int(Decimal(qty) * product.pack(unit).base_units)
        price = Decimal(prices[sku]["unit_price"])
        out.append({"line_ref": f"L{n}", "sku": sku, "unit": unit, "quantity": str(qty), "base_quantity": base,
                    "price_unit": product.price_unit, "unit_price": format_price(price),
                    "amount": format_amount(line_amount(price, product.price_unit_size, base))})
    addr = REF.customer(customer).addresses[0]
    return {
        "schema_version": "order-1.0", "dataset": dataset(erp), "external_ref": ref or f"HOS-{uuid.uuid4().hex[:12]}",
        "customer_id": customer, "po_reference": {"original": "PO 24-0187", "normalized": "24-0187"},
        "ship_to": {"address_id": addr.id, "lines": addr.lines, "city": addr.city, "state": addr.state,
                    "postal_code": addr.postal_code},
        "requested_date": None, "currency": "USD", "lines": out,
        "subtotal": format_amount(subtotal(Decimal(line["amount"]) for line in out)),
        "traceability": {"case_id": str(uuid.uuid4()), "revision": 1, "approval_id": "APR-1"},
    }


def key() -> str:
    return f"k-{uuid.uuid4()}"


def count(sandbox, sql, *args) -> int:
    with connect(sandbox.database_url) as conn:
        return next(iter(conn.execute(sql, args).fetchone().values()))


def available(erp, sku) -> int:
    return erp.inventory(sku)["levels"][0]["available"]


def set_stock(sandbox, sku, on_hand):
    with connect(sandbox.database_url, autocommit=True) as conn:
        conn.execute("UPDATE stock SET on_hand = reserved + %s WHERE sku = %s", (on_hand, sku))


# --- capabilities and reference reads -------------------------------------------------------------------------------

def test_capabilities_and_reference_reads(erp):
    caps = erp.require_capabilities()
    assert caps["contract_version"] == "1.0" and "lines[].unit_price" in caps["compared_fields"]
    assert erp.customer("CUS-1001")["customer"]["addresses"][0]["id"] == "ADR-1001-01"
    assert erp.product("BRK-7001")["product"]["price_unit_size"] == 24
    prices = erp.prices("CUS-1001")
    assert prices["price_version"] == "v1.1" and len(prices["prices"]) == 110
    assert available(erp, "ART-9101") == REF.on_hand("ART-9101")
    assert erp.customer("CUS-9999") is None


# --- create, replay and uniqueness ----------------------------------------------------------------------------------

def test_create_reserves_stock_and_returns_a_verifiable_receipt(erp, sandbox):
    before = available(erp, "BRK-7001")
    payload = make_payload(erp, [("BRK-7001", "case", 1), ("ART-9104", "carton", 2)])
    out = erp.create_order(payload, key())
    assert out.kind == "CREATED" and out.status == 201 and not out.replayed
    assert verify_receipt(payload, out.body).ok, verify_receipt(payload, out.body).problems
    assert out.body["lines"][0] == {"line_no": 1, "line_ref": "L1", "sku": "BRK-7001", "unit": "case",
                                    "quantity": "1", "base_quantity": 96, "price_unit": "box", "unit_price": "15.12",
                                    "amount": "60.48"}
    assert available(erp, "BRK-7001") == before - 96


def test_same_key_and_payload_returns_the_original_order(erp, sandbox):
    payload, k = make_payload(erp, [("BND-4002", "binder", 3)]), key()
    first = erp.create_order(payload, k)
    stock = available(erp, "BND-4002")
    again = erp.create_order(payload, k)
    assert again.kind == "CREATED" and again.replayed and again.body["order_id"] == first.body["order_id"]
    assert available(erp, "BND-4002") == stock
    assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = %s", payload["external_ref"]) == 1


def test_changed_payload_or_second_key_cannot_create_another_order(erp, sandbox):
    """AT-26."""
    payload, k = make_payload(erp, [("BND-4003", "binder", 2)]), key()
    first = erp.create_order(payload, k)
    changed = {**payload, "po_reference": {"original": "PO 24-0187 rev", "normalized": "24-0187"}}
    assert erp.create_order(changed, k).detail == "IDEMPOTENCY_CONFLICT"
    other = erp.create_order(payload, key())
    assert other.kind == "CONFLICT" and other.detail == "EXTERNAL_REFERENCE_EXISTS"
    assert other.body["error"]["order_id"] == first.body["order_id"]
    assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = %s", payload["external_ref"]) == 1


def test_concurrent_duplicates_create_one_order(erp, sandbox):
    payload, k = make_payload(erp, [("BND-4006", "pack", 1)]), key()
    with ThreadPoolExecutor(8) as pool:
        same_key = list(pool.map(lambda _: erp.create_order(payload, k), range(8)))
    assert {o.kind for o in same_key} == {"CREATED"} and len({o.body["order_id"] for o in same_key}) == 1
    other = make_payload(erp, [("BND-4007", "pack", 1)])
    with ThreadPoolExecutor(8) as pool:
        new_keys = list(pool.map(lambda _: erp.create_order(other, key()), range(8)))
    assert sorted(o.kind for o in new_keys) == ["CONFLICT"] * 7 + ["CREATED"]
    assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = ANY(%s)",
                 [payload["external_ref"], other["external_ref"]]) == 2


def test_competing_orders_never_oversell(erp, sandbox):
    set_stock(sandbox, "BND-4008", 50)
    payloads = [make_payload(erp, [("BND-4008", "pack", 2)]) for _ in range(6)]   # 20 base units each
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda p: erp.create_order(p, key()), payloads))
    assert sorted(o.kind for o in results) == ["CREATED"] * 2 + ["REJECTED"] * 4
    assert available(erp, "BND-4008") == 10


# --- business rejections: no order, no reservation ------------------------------------------------------------------

def test_duplicate_sku_lines_are_kept_and_stock_is_checked_in_aggregate(erp, sandbox):
    """AT-13: two lines for one SKU keep their own identity; stock is checked against their sum."""
    set_stock(sandbox, "BND-4004", 5)
    payload = make_payload(erp, [("BND-4004", "binder", 3), ("BND-4004", "binder", 3)])
    out = erp.create_order(payload, key())
    assert out.kind == "REJECTED" and [r["code"] for r in out.body["reasons"]] == ["INSUFFICIENT_STOCK"]
    assert available(erp, "BND-4004") == 5
    ok = make_payload(erp, [("BND-4004", "binder", 2), ("BND-4004", "binder", 3)])
    created = erp.create_order(ok, key())
    assert created.kind == "CREATED" and [ln["line_ref"] for ln in created.body["lines"]] == ["L1", "L2"]
    assert available(erp, "BND-4004") == 0
    assert count(sandbox, "SELECT base_quantity FROM reservations WHERE order_id = %s", created.body["order_id"]) == 5


@pytest.mark.parametrize("edit, code", [
    (lambda p: p["lines"][0].update(amount="61.48"), "AMOUNT_MISMATCH"),
    (lambda p: p.update(subtotal="1.00"), "SUBTOTAL_MISMATCH"),
    (lambda p: p["lines"][0].update(base_quantity=95), "BASE_QUANTITY_MISMATCH"),
    (lambda p: p["lines"][0].update(unit="pallet"), "UNIT_NOT_SOLD"),
    (lambda p: p["lines"][0].update(unit_price="15.00"), "PRICE_CHANGED"),
    (lambda p: p["lines"][0].update(price_unit="case"), "PRICE_UNIT_MISMATCH"),
    (lambda p: p["ship_to"].update(address_id="ADR-1002-01"), "UNKNOWN_SHIP_TO"),
    (lambda p: p.update(customer_id="CUS-9999"), "UNKNOWN_CUSTOMER"),
    (lambda p: p.update(currency="CAD"), "CURRENCY_UNSUPPORTED"),
])
def test_terms_that_differ_from_current_facts_are_rejected_with_no_create(erp, sandbox, edit, code):
    payload = make_payload(erp, [("BRK-7001", "case", 1)])
    edit(payload)
    before = available(erp, "BRK-7001")
    out = erp.create_order(payload, key())
    assert out.kind == "REJECTED" and code in [r["code"] for r in out.body["reasons"]]
    assert out.body["no_order_created"] and out.body["no_stock_reserved"]
    assert available(erp, "BRK-7001") == before
    assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = %s", payload["external_ref"]) == 0


def test_discontinued_sku_is_rejected(erp):
    payload = make_payload(erp, [("BRK-7001", "case", 1)])
    gone = REF.product("BND-4090")
    payload["lines"].append({"line_ref": "L2", "sku": gone.sku, "unit": gone.packaging[0].unit, "quantity": "1",
                             "base_quantity": gone.packaging[0].base_units, "price_unit": gone.price_unit,
                             "unit_price": format_price(gone.list_price), "amount": format_amount(gone.list_price)})
    out = erp.create_order(payload, key())
    assert out.kind == "REJECTED" and "DISCONTINUED_SKU" in [r["code"] for r in out.body["reasons"]]


def test_a_rejection_is_the_keys_final_answer_and_a_corrected_order_uses_a_new_key(erp, http):
    """AT-25 with SU-07: the price changes after review; the same key replays the rejection."""
    payload, k = make_payload(erp, [("ART-9105", "classpack", 1)]), key()
    admin(http, "/admin/faults", kind="change_price", external_ref=payload["external_ref"],
          params={"sku": "ART-9105", "unit_price": "6.75"})
    before = available(erp, "ART-9105")
    out = erp.create_order(payload, k)
    assert out.kind == "REJECTED" and out.body["reasons"][0]["code"] == "PRICE_CHANGED"
    assert out.body["reasons"][0]["expected"] == "6.75" and available(erp, "ART-9105") == before
    replay = erp.create_order(payload, k)
    assert replay.kind == "REJECTED" and replay.replayed
    corrected = make_payload(erp, [("ART-9105", "classpack", 1)], ref=payload["external_ref"])
    created = erp.create_order(corrected, key())
    assert created.kind == "CREATED" and created.body["lines"][0]["unit_price"] == "6.75"


def test_stock_that_changes_after_review_is_rejected_with_no_reservation(erp, http):
    payload = make_payload(erp, [("ART-9102", "classpack", 1)])   # 36 sets
    admin(http, "/admin/faults", kind="change_stock", external_ref=payload["external_ref"],
          params={"sku": "ART-9102", "on_hand": 10})
    out = erp.create_order(payload, key())
    assert out.kind == "REJECTED" and out.body["reasons"][0]["code"] == "INSUFFICIENT_STOCK"
    assert available(erp, "ART-9102") == 10


def test_a_request_that_breaks_the_contract_creates_nothing(erp):
    payload = make_payload(erp, [("BRK-7001", "case", 1)])
    payload["lines"][0]["unit_price"] = "15.120"   # not canonical: the hash would no longer be stable
    out = erp.create_order(payload, key())
    assert out.kind == "INVALID" and out.body["error"]["no_order_created"]
    payload.pop("requested_date")
    assert erp.create_order(payload, key()).kind == "INVALID"


# --- faults: ambiguous outcomes and receipts ------------------------------------------------------------------------

def test_throttle_and_transient_errors_then_the_same_key_succeeds(erp, http):
    payload, k = make_payload(erp, [("BND-4005", "box", 1)]), key()
    admin(http, "/admin/faults", kind="temporary_429", external_ref=payload["external_ref"],
          params={"retry_after": 7})
    throttled = erp.create_order(payload, k)
    assert throttled.kind == "THROTTLED" and throttled.retry_after == 7
    admin(http, "/admin/faults", kind="transient_5xx", external_ref=payload["external_ref"])
    assert erp.create_order(payload, k).kind == "UNKNOWN"   # a 5xx proves nothing about the order
    assert erp.create_order(payload, k).kind == "CREATED"


def test_a_wrong_receipt_fails_verification_and_lookup_shows_the_truth(erp, http):
    """AT-27: HTTP 201 with wrong totals or a missing line is never a confirmed order."""
    for mutation, problem in [("subtotal", "subtotal"), ("drop_line", "missing from receipt"),
                              ("payload_sha256", "payload hash differs")]:
        payload = make_payload(erp, [("BND-4002", "binder", 1), ("BND-4003", "binder", 1)])
        admin(http, "/admin/faults", kind="mismatched_receipt", external_ref=payload["external_ref"],
              params={"mutation": mutation})
        out = erp.create_order(payload, key())
        check = verify_receipt(payload, out.body)
        assert out.kind == "CREATED" and not check.ok and any(problem in p for p in check.problems), check.problems
        truth = erp.lookup_by_external_reference(payload["dataset"], payload["external_ref"])
        assert truth.found and verify_receipt(payload, truth.receipt).ok


def test_lookup_that_lags_a_commit_is_not_proof_of_absence(erp, http, sandbox):
    """AT-24: no new key; retrying the same key returns the original order."""
    payload, k = make_payload(erp, [("BND-4005", "box", 1)]), key()
    admin(http, "/admin/faults", kind="delay_lookup_visibility", external_ref=payload["external_ref"],
          params={"seconds": 60})
    first = erp.create_order(payload, k)
    miss = erp.lookup_by_external_reference(payload["dataset"], payload["external_ref"])
    assert not miss.found and "not proof" in miss.detail
    again = erp.create_order(payload, k)
    assert again.replayed and again.body["order_id"] == first.body["order_id"]
    assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = %s", payload["external_ref"]) == 1


def test_a_request_processed_twice_at_once_creates_one_order(erp, http, sandbox):
    payload = make_payload(erp, [("ART-9101", "case", 1)])
    admin(http, "/admin/faults", kind="replay_concurrently", external_ref=payload["external_ref"])
    assert erp.create_order(payload, key()).kind == "CREATED"
    assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = %s", payload["external_ref"]) == 1
    events = http.get("/admin/fault-events", headers={"Authorization": f"Bearer {ADMIN}"}).json()["events"]
    [event] = [e for e in events if e["external_ref"] == payload["external_ref"]]
    assert sorted(r["status"] for r in event["ground_truth"]["results"]) == [200, 201]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_commit_then_dropped_response_reconciles_to_the_original_order(sandbox, http, erp):
    """AT-20 over a real socket: the client times out after the order committed."""
    port = _free_port()
    env = {**os.environ, "SANDBOX_DATABASE_URL": sandbox.database_url, "SANDBOX_API_TOKEN": API,
           "SANDBOX_ADMIN_TOKEN": ADMIN, "SANDBOX_FAULTS_ENABLED": "1"}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "sandbox_erp.app:create_app",
                               "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
                              cwd=REPO, env=env)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1)
                break
            except httpx.TransportError:
                assert time.monotonic() < deadline, "sandbox did not start"
                time.sleep(0.2)
        remote = ErpAdapter(f"http://127.0.0.1:{port}", API, timeout=1.5)
        payload, k = make_payload(erp, [("BND-4002", "case", 1)]), key()
        admin(http, "/admin/faults", kind="drop_response_after_commit", external_ref=payload["external_ref"],
              params={"hold_seconds": 5})
        lost = remote.create_order(payload, k)
        assert lost.kind == "UNKNOWN" and lost.detail.startswith("timeout")
        found = remote.lookup_by_external_reference(payload["dataset"], payload["external_ref"])
        assert found.found and verify_receipt(payload, found.receipt).ok
        retry = remote.create_order(payload, k)
        assert retry.kind == "CREATED" and retry.replayed and retry.body["order_id"] == found.receipt["order_id"]
        assert count(sandbox, "SELECT count(*) FROM orders WHERE external_ref = %s", payload["external_ref"]) == 1
        remote.close()
    finally:
        server.terminate()
        server.wait(10)


# --- access, reset and immutability ---------------------------------------------------------------------------------

def test_tokens_are_required_and_faults_are_off_unless_enabled(sandbox, http):
    assert http.get("/v1/capabilities").status_code == 401
    assert http.get("/v1/capabilities", headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 401
    assert http.post("/admin/reset", headers={"Authorization": f"Bearer {API}"}).status_code == 401
    off = TestClient(create_app(SandboxSettings(sandbox.database_url, API, ADMIN, faults_enabled=False)))
    r = off.post("/admin/faults", json={"kind": "transient_5xx"}, headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 404
    unset = TestClient(create_app(SandboxSettings(sandbox.database_url, "", "", faults_enabled=False)))
    assert unset.get("/v1/capabilities", headers={"Authorization": "Bearer "}).status_code == 401


def test_orders_and_receipts_are_append_only(sandbox, erp):
    erp.create_order(make_payload(erp, [("BND-4002", "binder", 1)]), key())
    with connect(sandbox.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE orders SET subtotal = 0")
    with connect(sandbox.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM idempotency_records")


# --- the owner's compare-and-set reset (RC1-774, ADR 0031 section 4.2) ------------------------------------------------

OWNER, RESET = "harbor:harbor", "test-reset-token"


def owned(sandbox, **over):
    values = {"reset_owner": OWNER, "reset_token": RESET, **over}
    return TestClient(create_app(dataclasses.replace(sandbox, **values)))


def cas(client, dataset, expect_current, owner=OWNER, token=RESET):
    return client.post("/admin/datasets", json={"dataset": dataset, "expect_current": expect_current, "owner": owner},
                       headers={"Authorization": f"Bearer {token}"})


def test_the_owner_resets_by_compare_and_set_and_a_retired_dataset_never_returns(sandbox, erp):
    c = owned(sandbox)
    caps = c.get("/v1/capabilities", headers={"Authorization": f"Bearer {API}"}).json()
    with connect(sandbox.database_url) as conn:
        identity = sandbox_id(conn)
    assert caps["sandbox_id"] == identity and uuid.UUID(identity)
    before = caps["dataset"]
    assert cas(c, "harbor-v1-cas-0001", before, token=ADMIN).status_code == 401      # never the admin token
    assert cas(c, "harbor-v1-cas-0001", before, token=API).status_code == 401
    r = cas(c, "harbor-v1-cas-0001", before, owner="harbor:another")
    assert (r.status_code, r.json()["error"]["code"]) == (403, "NOT_OWNER")
    unowned = owned(sandbox, reset_owner="")
    assert cas(unowned, "harbor-v1-cas-0001", before).status_code == 403
    r = cas(c, "harbor-v1-cas-0001", "harbor-v1-not-current")
    assert (r.status_code, r.json()["code"], r.json()["current"]) == (409, "STALE_RESET", before)
    assert dataset(erp) == before                                                      # nothing written
    r = cas(c, "harbor-v1-cas-0001", before)
    assert (r.status_code, r.json()["code"], r.json()["sandbox_id"]) == (201, "SEEDED", identity)
    assert dataset(erp) == "harbor-v1-cas-0001"
    r = cas(c, "harbor-v1-cas-0001", before)                                           # a replay
    assert (r.status_code, r.json()["code"]) == (200, "ALREADY_CURRENT")
    r = cas(c, before, "harbor-v1-cas-0001")                                           # never reactivated
    assert (r.status_code, r.json()["code"]) == (409, "RETIRED_FOREVER")
    r = c.post("/admin/reset", headers={"Authorization": f"Bearer {ADMIN}"})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "OWNED_USE_CAS")
    with connect(sandbox.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE datasets SET retired_at = NULL WHERE id = %s", (before,))
    with connect(sandbox.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE datasets SET retired_at = now() WHERE id = %s", (before,))   # set once
    with connect(sandbox.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("DELETE FROM datasets WHERE id = %s", (before,))
    for sql in ("UPDATE sandbox_identity SET sandbox_id = gen_random_uuid()", "DELETE FROM sandbox_identity",
                "INSERT INTO sandbox_identity (singleton) VALUES (true)", "TRUNCATE sandbox_identity"):
        with connect(sandbox.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(sql)


def test_two_identical_resets_at_once_answer_seeded_then_already_current(sandbox):
    """The second waits on the reset lock and then sees the first's commit whole: ALREADY_CURRENT, never a false
    RETIRED_FOREVER (which Harbor would take as permanent refutation)."""
    dataset = f"harbor-v1-twin-{uuid.uuid4().hex[:8]}"
    connected = queue.Queue()

    def second_reset():
        with connect(sandbox.database_url, autocommit=True) as conn:
            connected.put(conn.info.backend_pid)
            return seed_named(conn, dataset, expected)

    with connect(sandbox.database_url, autocommit=True) as first:
        expected = first.execute("SELECT id FROM datasets WHERE retired_at IS NULL").fetchone()["id"]
        with ThreadPoolExecutor(1) as pool:
            with first.transaction():
                assert seed_named(first, dataset, expected)[0] == "SEEDED"
                second = pool.submit(second_reset)
                pid = _until_connected(second, connected)
                _until_blocked_by(first, pid, second)
            code, detail = second.result(timeout=10)
    assert (code, detail["current"]) == ("ALREADY_CURRENT", dataset)


def _until_connected(future, connected: queue.Queue, seconds: float = 10) -> int:
    """The second reset's backend pid, once it has connected. RC1-799: the old poll could not tell a connect that
    failed or never finished from a reset that did not wait, and never read the thread's outcome."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with contextlib.suppress(queue.Empty):
            return connected.get(timeout=0.02)
        if future.done():
            future.result()     # raises what the thread raised
            raise AssertionError("the second reset returned without connecting")
    raise AssertionError(f"the second reset did not connect within {seconds:g} s")


def _until_blocked_by(first, pid: int, future, seconds: float = 10) -> None:
    """Postgres shows this exact backend blocked by `first` (pg_blocking_pids), not any ungranted lock."""
    deadline = time.monotonic() + seconds
    while not first.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s)) AS blocked", (pid,)
                            ).fetchone()["blocked"]:
        if future.done():
            raise AssertionError(f"the second reset finished without waiting: {future.result()}")
        assert time.monotonic() < deadline, f"the second reset connected but did not wait within {seconds:g} s"
        time.sleep(0.02)


def test_a_create_racing_the_retirement_commits_first_or_is_refused(sandbox, erp):
    """The create checks its dataset inside its own transaction, holding the row FOR SHARE; seeding holds it FOR
    UPDATE. A create that passed the early check while seeding was retiring the dataset waits, then is refused."""
    payload = make_payload(erp, [("BND-4002", "binder", 1)])
    out = []
    with connect(sandbox.database_url) as seeding:
        seeding.execute("SELECT id FROM datasets WHERE id = %s FOR UPDATE", (payload["dataset"],))
        creating = threading.Thread(target=lambda: out.append(erp.create_order(payload, key())))
        creating.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with connect(sandbox.database_url) as probe:
                if probe.execute("SELECT count(*) AS n FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                                 "WHERE NOT l.granted AND a.datname = current_database()").fetchone()["n"]:
                    break
            time.sleep(0.02)
        else:
            raise AssertionError("the create did not wait for the seeding")
        seeding.execute("UPDATE datasets SET retired_at = now() WHERE id = %s", (payload["dataset"],))
        _insert_dataset(seeding, f"harbor-v1-race-{uuid.uuid4().hex[:6]}", "v1")
        seeding.commit()
    creating.join(30)
    assert out[0].kind == "CONFLICT" and out[0].detail == "DATASET_RETIRED"
    with connect(sandbox.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM orders WHERE external_ref = %s",
                            (payload["external_ref"],)).fetchone()["n"] == 0


def test_reset_retires_the_dataset_so_old_requests_cannot_create(erp, http):
    """Runs last in this module: it replaces the dataset the other tests use."""
    old = make_payload(erp, [("BND-4002", "binder", 1)])
    new_dataset = admin(http, "/admin/reset")["dataset"]
    assert dataset(erp) == new_dataset != old["dataset"]
    out = erp.create_order(old, key())
    assert out.kind == "CONFLICT" and out.detail == "DATASET_RETIRED"
    fresh = make_payload(erp, [("BND-4002", "binder", 1)])
    assert erp.create_order(fresh, key()).kind == "CREATED"
    assert available(erp, "BND-4002") == REF.on_hand("BND-4002") - 1


# --- the read-only destination page (RC1-757, ADR 0046 Q4) ----------------------------------------------------------

def test_the_destination_page_shows_one_order_its_hash_key_and_every_request_and_needs_the_admin_token(erp, http):
    payload, k = make_payload(erp, [("BND-4002", "binder", 2)]), key()
    first = erp.create_order(payload, k)
    erp.create_order(payload, k)                                     # a resend under the same key: still one order
    path = f"/admin/orders/view?external_ref={payload['external_ref']}"
    assert http.get(path).status_code == 401
    assert http.get(path, headers={"Authorization": f"Bearer {API}"}).status_code == 401
    r = http.get(path, headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    page = r.text
    assert "Orders with this external reference: 1" in page and "Create requests received: 2" in page
    assert first.body["order_id"] in page and first.body["payload_sha256"] in page and k in page
    assert "BND-4002" in page and "Synthetic" in page


def test_the_destination_page_escapes_what_it_shows(http):
    r = http.get("/admin/orders/view", params={"external_ref": "<script>x</script>"},
                 headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200 and "<script>" not in r.text and "&lt;script&gt;" in r.text
    assert "Orders with this external reference: 0" in r.text
