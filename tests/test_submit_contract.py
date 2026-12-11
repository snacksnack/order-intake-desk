"""Response classification and receipt verification (RC1-748, ADR 0020; contract v1.2). Pure: no database, no
network, no model. Every malformed shape becomes a recorded classification or a receipt problem, never an exception.
"""

import copy
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from harbor import worker
from harbor.erp import CapabilityError, canonical_bytes, classify, payload_sha256, verify_receipt
from harbor.settings import Settings

COMMAND = {
    "schema_version": "order-1.0", "dataset": "ds-1", "external_ref": "HOS-ABCDEF0123456789", "customer_id": "CUS-1001",
    "po_reference": {"original": "PO 1", "normalized": "po 1"},
    "ship_to": {"address_id": "A-1", "lines": ["1 Main"], "city": "X", "state": "NY", "postal_code": "10001"},
    "requested_date": None, "currency": "USD",
    "lines": [{"line_ref": "L1", "sku": "PEN-2001", "unit": "box", "quantity": "2", "base_quantity": 24,
               "price_unit": "box", "unit_price": "9.60", "amount": "19.20"},
              {"line_ref": "L2", "sku": "PEN-2001", "unit": "box", "quantity": "1", "base_quantity": 12,
               "price_unit": "box", "unit_price": "9.60", "amount": "9.60"}],
    "subtotal": "28.80", "traceability": {"case_id": "c", "revision": 1, "approval_id": "a"},
}
SHA = payload_sha256(COMMAND)


def receipt(**over) -> dict:
    r = {"order_id": "SO-1", "dataset": "ds-1", "external_ref": COMMAND["external_ref"], "customer_id": "CUS-1001",
         "payload_sha256": SHA, "accepted": copy.deepcopy(COMMAND), "committed_at": "2026-12-09T12:00:00+00:00",
         "currency": "USD", "subtotal": "28.80",
         "lines": [{"line_no": n, **{k: ln[k] for k in ("line_ref", "sku", "unit", "quantity", "base_quantity",
                                                        "price_unit", "unit_price", "amount")}}
                   for n, ln in enumerate(COMMAND["lines"], 1)]}
    r.update(over)
    return r


def check(r, **kw):
    return verify_receipt(COMMAND, r, expected_sha256=SHA, expected_dataset="ds-1", **kw).problems


# --- canonical bytes --------------------------------------------------------------------------------------------------

def test_the_bytes_sent_are_the_canonical_encoding_whatever_the_key_order():
    shuffled = json.loads(json.dumps(COMMAND))
    shuffled = dict(reversed(list(shuffled.items())))
    assert canonical_bytes(shuffled) == canonical_bytes(COMMAND)
    assert canonical_bytes(COMMAND).startswith(b'{"currency":"USD","customer_id"')


# --- classify ---------------------------------------------------------------------------------------------------------

def j(obj) -> bytes:
    return json.dumps(obj).encode()


NO_CREATE = {"rejected": True, "no_order_created": True, "no_stock_reserved": True, "reasons": []}


@pytest.mark.parametrize(("status", "body", "kind", "replayed"), [
    (201, receipt(), "CREATED", False),
    (200, {**receipt(), "replayed": True}, "CREATED", True),
    (422, NO_CREATE, "REJECTED", False),
    (422, {**NO_CREATE, "replayed": True}, "REJECTED", True),
    (200, {**NO_CREATE, "replayed": True}, "REJECTED", True),
])
def test_proven_outcomes(status, body, kind, replayed):
    out = classify(status, j(body))
    assert (out.kind, out.replayed) == (kind, replayed)


@pytest.mark.parametrize("missing", ["rejected", "no_order_created", "no_stock_reserved"])
@pytest.mark.parametrize("status", [200, 422])
def test_a_rejection_needs_all_three_guarantees_fresh_or_replayed(status, missing):
    body = {**NO_CREATE, "replayed": status == 200}
    del body[missing]
    assert classify(status, j(body)).kind == "UNKNOWN"
    assert classify(status, j({**body, missing: "true"})).kind == "UNKNOWN"   # a string is not the guarantee


@pytest.mark.parametrize(("status", "content", "detail"), [
    (201, b"<html>", "not JSON"),
    (201, b"\xff\xfe", "not JSON"),
    (201, b'["SO-1"]', "not an object"),
    (201, b"null", "not an object"),
    (201, b'{"order_id": 17}', "malformed order id"),
    (201, b'{"order_id": ""}', "without an order id"),
    (409, b'{"error": "conflict"}', "without a no-create guarantee"),
    (429, b'{"error": {"code": "THROTTLED"}}', "without a no-create guarantee"),
    (400, b'{"error": {"no_order_created": "yes"}}', "without a no-create guarantee"),
    (503, b'{"error": {"code": "UNAVAILABLE"}}', "UNAVAILABLE"),
    (502, b"{}", "HTTP 502"),
])
def test_anything_that_proves_nothing_is_unknown(status, content, detail):
    out = classify(status, content)
    assert out.kind == "UNKNOWN" and detail in out.detail


THROTTLE = j({"error": {"code": "THROTTLED", "no_order_created": True}})


def test_retry_after_seconds_and_dates():
    assert classify(429, THROTTLE, "7").retry_after == 7
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert 25 < classify(429, THROTTLE, future).retry_after <= 30


@pytest.mark.parametrize("value", [None, "soon", "-3", "nan", "inf", "Wed, 99 Foo"])
def test_an_unusable_retry_after_is_reported_not_trusted(value):
    out = classify(429, THROTTLE, value)
    assert out.kind == "THROTTLED" and out.retry_after is None and "Retry-After" in out.detail


def test_conflict_and_invalid_carry_their_codes():
    assert classify(409, j({"error": {"code": "EXTERNAL_REFERENCE_EXISTS", "no_order_created": True}})).detail \
        == "EXTERNAL_REFERENCE_EXISTS"
    assert classify(400, j({"error": {"code": "INVALID_REQUEST", "no_order_created": True}})).kind == "INVALID"


# --- verify_receipt ---------------------------------------------------------------------------------------------------

def test_a_complete_matching_receipt_verifies_with_duplicate_sku_lines_kept_apart():
    assert check(receipt()) == []


def _lines(**change):
    r = receipt()
    r["lines"][1].update(change)
    return r


@pytest.mark.parametrize(("r", "needle"), [
    (receipt(accepted=None), "missing the accepted payload"),
    (receipt(dataset="ds-2"), "dataset"),
    (receipt(dataset=None), "missing dataset"),
    (receipt(payload_sha256="0" * 64), "payload hash differs"),
    (receipt(subtotal="28.81"), "subtotal"),
    (receipt(subtotal="abc"), "subtotal"),
    (receipt(committed_at="yesterday"), "not a timestamp"),
    (receipt(lines=[]), "missing lines"),
    (receipt(lines="L1,L2"), "missing lines"),
    (receipt(lines=[None, 3]), "malformed"),
    (_lines(price_unit="each"), "L2 price_unit"),
    (_lines(base_quantity=True), "L2 base_quantity"),
    (_lines(quantity="1.0000001"), "L2 quantity"),
    (_lines(unit_price="9.6x"), "L2 unit_price"),
    (_lines(line_ref="L9"), "L2 missing"),
    (_lines(line_ref="L1"), "mapped twice"),
])
def test_every_missing_or_contradictory_field_is_a_problem(r, needle):
    problems = check(r)
    assert any(needle in p for p in problems), problems


def test_a_matching_claimed_hash_does_not_excuse_contradictory_content():
    r = receipt()
    r["lines"][0]["amount"] = "99.00"       # hash and accepted payload still claim the approved command
    assert r["payload_sha256"] == SHA and check(r) == ["line L1 amount: receipt '99.00' != approved '19.20'"]
    a = receipt()
    a["accepted"]["subtotal"] = "1.00"
    assert {"accepted payload does not hash to the approved command hash",
            "accepted payload differs from the approved command"} <= set(check(a))


def test_the_expected_hash_is_the_stored_one_not_a_recomputation():
    assert any("does not hash to the stored command hash" in p
               for p in verify_receipt(COMMAND, receipt(), expected_sha256="f" * 64, expected_dataset="ds-1").problems)


@pytest.mark.parametrize("r", [None, [], "SO-1", 7])
def test_a_receipt_that_is_not_an_object_is_a_problem_not_an_exception(r):
    assert check(r)


# --- startup ----------------------------------------------------------------------------------------------------------

def test_the_worker_refuses_a_destination_without_the_required_guarantees(monkeypatch):
    def weak(self):
        raise CapabilityError("destination lacks required guarantees: atomic_acceptance")
    monkeypatch.setattr("harbor.erp.ErpAdapter.require_capabilities", weak)
    settings = Settings("postgresql://x", "b", "us-east-1", None, "dev-local", erp_url="http://erp", erp_token="t")
    with pytest.raises(SystemExit, match="refuses this destination"):
        worker.submit_adapter(settings)


def test_the_worker_refuses_to_start_without_erp_config(monkeypatch):
    monkeypatch.setattr("sys.argv", ["harbor.worker", "--once"])
    monkeypatch.setattr(Settings, "from_env", classmethod(
        lambda cls: Settings("postgresql://x", "b", "us-east-1", None, "dev-local")))
    with pytest.raises(SystemExit, match="HARBOR_ERP_URL, HARBOR_ERP_TOKEN"):
        worker.main()


# --- hostile shapes (review of 225d000) ------------------------------------------------------------------------------

@pytest.mark.parametrize("token", ["1e400", "-1e400", "NaN", "Infinity", "-Infinity"])
def test_a_non_finite_number_never_reaches_hashing(token):
    text = json.dumps(receipt()).replace('"subtotal": "28.80"', f'"subtotal": {token}')
    out = classify(201, text.encode())
    assert out.kind == "CREATED" and out.raw == text and "non-finite" in out.detail
    assert out.body["subtotal"] == out.body["accepted"]["subtotal"] == "<non-finite number>"
    problems = check(out.body)                       # no exception: the hash of `accepted` is just a mismatch
    assert any("accepted payload" in p for p in problems) and any("subtotal" in p for p in problems)


def test_verify_receipt_survives_an_unhashable_accepted_payload():
    assert "MISMATCH:accepted_sha256" in verify_receipt(COMMAND, receipt(accepted={"x": float("inf")}),
                                                        expected_sha256=SHA, expected_dataset="ds-1").codes


@pytest.mark.parametrize(("content", "detail"), [
    (b"[" * 100_000 + b"]" * 100_000, "not JSON"),
    (b'{"order_id": "SO-1", "n": ' + b"9" * 5000 + b"}", "not JSON"),     # beyond Python's int-from-text limit
    (b'{"order_id": "SO 1; DROP"}', "malformed order id"),
    (b'{"order_id": "' + b"S" * 101 + b'"}', "malformed order id"),
])
def test_unrepresentable_or_suspicious_bodies_are_unknown_with_raw_kept_when_unparsed(content, detail):
    out = classify(201, content)
    assert out.kind == "UNKNOWN" and detail in out.detail
    if out.body is None:
        assert out.raw is not None and len(out.raw) <= 65_536


def test_nul_is_replaced_so_the_body_can_be_stored():
    out = classify(201, json.dumps({**receipt(), "customer_id": "CUS\u00001001"}).encode())
    assert out.body["customer_id"] == "CUS�1001" and "\x00" not in out.raw and out.kind == "CREATED"


@pytest.mark.parametrize("value", ["1e300", "86401", "Fri, 31 Dec 9999 23:59:59 GMT", "1" * 400])
def test_a_retry_after_beyond_the_bound_is_throttled_with_no_schedule(value):
    out = classify(429, THROTTLE, value)
    assert (out.kind, out.retry_after) == ("THROTTLED", None) and value not in out.detail


def test_details_and_codes_never_repeat_destination_values():
    secret = "PLANTED-SECRET-1"
    for status, body, header in [(409, {"error": {"code": secret.lower(), "no_order_created": True}}, None),
                                 (400, {"error": {"code": secret, "no_order_created": True}}, None),
                                 (503, {"error": {"code": f"x {secret}"}}, None),
                                 (429, {"error": {"no_order_created": True}}, secret)]:
        out = classify(status, j(body), header)
        assert secret not in (out.detail or "") and secret.lower() not in (out.detail or "")
    r = receipt(customer_id=secret, committed_at=secret)
    r["lines"].append({"line_ref": secret})
    r["lines"][0]["sku"] = secret
    result = verify_receipt(COMMAND, r, expected_sha256=SHA, expected_dataset="ds-1")
    assert secret in " ".join(result.problems) and secret not in " ".join(result.codes)
    assert len(result.codes) == len(result.problems)


# --- surrogates and code-shaped secrets (review of 92fc9bd) ----------------------------------------------------------

def test_unpaired_surrogates_in_keys_and_values_are_replaced_and_the_raw_kept():
    content = b'{"order_id": "SO-1", "message": "\\ud800", "\\udfff": ["x\\udc00y"], "ok": "\\ud83d\\ude00"}'
    out = classify(201, content)
    assert out.kind == "CREATED" and out.raw == content.decode() and "unstorable" in out.detail
    assert out.body["message"] == "�" and out.body["�"] == ["x�y"]
    assert out.body["ok"] == "\U0001f600"                       # a proper surrogate pair is a real character
    payload_sha256(out.body)                                      # hashable
    out.body["message"].encode("utf-8")                           # and encodable, so Postgres takes it


def test_a_clean_body_is_not_marked_lossy():
    out = classify(201, j(receipt()))
    assert out.raw is None and out.detail is None


CODE_SHAPED = "CUSTOMER_SECRET_123456"


def test_only_contract_codes_are_repeated():
    from harbor.erp import UNRECOGNIZED, error_code, rejection_code
    assert error_code(CODE_SHAPED) == rejection_code(CODE_SHAPED) == UNRECOGNIZED
    assert error_code("EXTERNAL_REFERENCE_EXISTS") == "EXTERNAL_REFERENCE_EXISTS"
    assert rejection_code("PRICE_CHANGED") == "PRICE_CHANGED" and error_code("PRICE_CHANGED") == UNRECOGNIZED
    for status, extra in [(409, {"no_order_created": True}), (400, {"no_order_created": True}), (503, {}),
                          (429, {}), (502, {"no_order_created": True})]:
        out = classify(status, j({"error": {"code": CODE_SHAPED, **extra}}), "5")
        assert CODE_SHAPED not in (out.detail or "")


def test_the_allow_list_covers_every_code_the_sandbox_sends():
    """Drift guard: harbor/erp.py does not import the sandbox, so compare against the sandbox's source text."""
    import re
    from pathlib import Path

    from harbor.erp import ERROR_CODES, REJECTION_CODES
    root = Path(__file__).resolve().parent.parent / "sandbox_erp"
    pattern = re.compile(r'(?:_error\(\d+, |reason\(|"code": )"([A-Z][A-Z0-9_]+)"')
    sent = {m for f in ("orders.py", "app.py") for m in pattern.findall((root / f).read_text())}
    # the fault-arming and dataset-reset endpoints (RC1-774), never on the order API
    admin_only = {"UNKNOWN_FAULT", "NOT_OWNER", "OWNED_USE_CAS"}
    assert len(sent) >= 20
    assert sent - admin_only <= ERROR_CODES | REJECTION_CODES, sent - admin_only - ERROR_CODES - REJECTION_CODES
