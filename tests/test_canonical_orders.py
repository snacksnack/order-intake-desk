"""The hand-authored expected orders must agree with the reference data and the money rules.

Expected values in eval/canonical were typed by hand, not computed by harbor, so this is an independent check in
both directions: a wrong fixture or a wrong rule fails here.
"""

from decimal import Decimal

import pytest

from harbor.money import DocLine, check_document_arithmetic, line_amount, subtotal
from harbor.units import normalize
from tests.conftest import canonical_cases

# The seed corpus. heldout-2 has its own checks in test_heldout_2.py.
CASES = [c for c in canonical_cases() if c["split"] in ("dev", "heldout")]
EXCEPTION_CODES = {
    "CUSTOMER_UNRESOLVED", "PO_MISSING_OR_COLLISION", "MULTIPLE_ORDERS", "AMBIGUOUS_PRODUCT", "UNKNOWN_UNIT",
    "INVALID_QUANTITY", "PRICE_MISMATCH", "TOTAL_MISMATCH", "UNSUPPORTED_TERMS", "ADDRESS_UNRESOLVED",
    "INSUFFICIENT_STOCK", "SOURCE_CONFLICT", "POSSIBLE_AMENDMENT", "VALIDATION_STALE", "REQUESTED_DATE_UNSUPPORTED",
    "TECHNICAL_PROCESSING_ERROR",
}
RESOLVED = [(c, line) for c in CASES for line in c["expected"]["lines"] if line.get("line_amount")]


def _id(item):
    case, line = item
    return f"{case['case_id']}-L{line['line']}"


def test_corpus_shape():
    assert len(CASES) == 15
    by_customer = {}
    for case in CASES:
        by_customer.setdefault(case["customer_id"], []).append(case)
        assert case["synthetic"] is True
    assert {cid: len(v) for cid, v in by_customer.items()} == {"CUS-1001": 5, "CUS-1002": 5, "CUS-1003": 5}
    outcomes = {c["expected"]["outcome"] for c in CASES}
    assert outcomes == {"ready", "needs_review", "rejected_input"}  # clean, ambiguous and invalid all present


@pytest.mark.parametrize("item", RESOLVED, ids=_id)
def test_expected_line_reproduces(ref, item):
    case, exp = item
    product = ref.product(exp["sku"])
    assert product.status == "active"
    qty = normalize(product, exp["order_unit"], Decimal(exp["order_qty"]))
    assert (qty.base_unit, qty.base_qty) == (exp["base_unit"], exp["base_qty"])
    assert exp["price_unit"] == product.price_unit
    authoritative = ref.price(case["customer_id"], exp["sku"]).unit_price
    assert Decimal(exp["unit_price"]) == authoritative, "expected orders always carry the authoritative price"
    assert line_amount(authoritative, product.price_unit_size, qty.base_qty) == Decimal(exp["line_amount"])
    assert ref.on_hand(exp["sku"]) >= qty.base_qty, "fixture orders must be in stock unless stock is the point"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["case_id"])
def test_case_is_internally_consistent(ref, case):
    exp = case["expected"]
    assert {x["code"] for x in exp["exceptions"]} <= EXCEPTION_CODES
    if exp["outcome"] == "ready":
        assert exp["exceptions"] == []
        assert all(line.get("line_amount") for line in exp["lines"])
    if exp["outcome"] == "needs_review":
        assert exp["exceptions"], "a case needing review names its blockers"
    if exp["outcome"] == "rejected_input":
        assert exp["rejection"]["code"] and exp["lines"] == []
        return
    if exp["subtotal"] is not None:
        assert subtotal(Decimal(line["line_amount"]) for line in exp["lines"]) == Decimal(exp["subtotal"])
    header = exp["header"]
    assert header["customer_id"] == case["customer_id"]
    addresses = {a.id for a in ref.customer(case["customer_id"]).addresses}
    assert header["ship_to_address_id"] is None or header["ship_to_address_id"] in addresses


@pytest.mark.parametrize("case", [c for c in CASES if c["format"] == "pdf"], ids=lambda c: c["case_id"])
def test_pdf_source_arithmetic(case):
    """Gate 0 section 2: document arithmetic (each line, then the subtotal) is checked on the document's own
    quoted prices. A stale quote is PRICE_MISMATCH only; none of the seed PDFs has an arithmetic error."""
    src = case["source"]
    lines = [DocLine(i, Decimal(x["qty"]), Decimal(x["unit_price"]), Decimal(x["amount"]))
             for i, x in enumerate(src["lines"], start=1)]
    assert check_document_arithmetic(lines, Decimal(src["stated_subtotal"])) == []
    mismatched = {x["line"] for x in case["expected"]["exceptions"] if x["code"] == "PRICE_MISMATCH"}
    for i, (line, exp) in enumerate(zip(src["lines"], case["expected"]["lines"], strict=True), start=1):
        assert (line["unit_price"] != exp["unit_price"]) == (i in mismatched)


@pytest.mark.parametrize("case", [c for c in CASES if c["format"] == "xlsx" and c["expected"]["lines"]],
                         ids=lambda c: c["case_id"])
def test_customer_item_codes_resolve_as_expected(ref, case):
    for row, exp in zip(case["source"]["rows"], case["expected"]["lines"], strict=True):
        item = ref.customer_item(case["customer_id"], row["customer_item_reference"])
        assert item.family in case["alias_families"]
        if exp.get("sku"):
            assert (item.sku, item.unit) == (exp["sku"], exp["order_unit"])
        else:
            assert ref.product(item.sku).status == "discontinued" and item.sku in exp["candidates"]


def test_prd_example_is_a_fixture():
    lf01 = next(c for c in CASES if c["case_id"] == "LF-01")
    assert lf01["expected"]["subtotal"] == "136.80"
    assert [(x["base_qty"], x["line_amount"]) for x in lf01["expected"]["lines"]] == [(20, "108.00"), (36, "28.80")]
