"""Commercial and availability validation (RC1-744): PRD 3.1, 9, 13, SU-04; AT-10..13. Pure, no database, no model."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from harbor.hashing import sha256_json
from harbor.reference import load_reference
from harbor.resolution import resolve
from harbor.validation import (
    RULESET_VERSION,
    Facts,
    PriceFact,
    SnapshotFacts,
    money_text,
    validate,
)
from scripts.measure_validation import measure
from tests.test_extraction import F, ev

ACCOUNT = "WM-20417"   # Whitlock & Marsh, CUS-1001
SHIP_TO = "200 Wharf Street, Suite 1400, Port Calder, MA 01999"


@pytest.fixture(scope="module")
def ref():
    return load_reference("v1")


def present(value, seg="a1.l1"):
    return F("present", value, [ev(seg, value)])


def line(code=None, qty=None, unit=None, price=None, amount=None, desc=None, **status):
    fields = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    for name, value in (("item_code", code), ("description", desc), ("quantity", qty), ("unit", unit),
                        ("unit_price", price), ("amount", amount)):
        if value is not None:
            fields[name] = present(value)
    for name, f in status.items():
        fields[name] = f
    return fields


def draft(*lines, po="WM-PO-1", subtotal=None, charges=(), currency=None, requested=None, ship_to=SHIP_TO,
          account=ACCOUNT, **header_over):
    header = {k: F() for k in ("buyer_name", "buyer_account", "po_number", "po_date", "requested_date", "ship_to",
                               "bill_to", "stated_subtotal", "currency")}
    for key, value in (("buyer_account", account), ("po_number", po), ("ship_to", ship_to),
                       ("stated_subtotal", subtotal), ("currency", currency), ("requested_date", requested)):
        if value is not None:
            header[key] = present(value)
    header.update(header_over)
    return {"header": header, "lines": list(lines),
            "charges": [{"label": present(label), "amount": present(amount)} for label, amount in charges],
            "instructions_in_document": []}


def run(ref, d, facts=None, age=0):
    """Resolve and validate; by default against the snapshot with the clock pinned `age` seconds after it."""
    resolution = resolve(ref, d)
    facts = facts or SnapshotFacts(ref).fetch(resolution.customer.customer_id,
                                              [ln.sku for ln in resolution.lines if ln.sku])
    return validate(ref, {"draft": d, "resolution": resolution.to_json()}, facts,
                    facts.observed_at + timedelta(seconds=age))


def blockers(report):
    return sorted((e["code"], e["line"]) for e in report.exceptions if e["severity"] == "blocking")


def check(report, rule, line=None):
    return next(c for c in report.checks if c.rule == rule and c.line == line)


# --- AT-11: pack conversion and rounding ---------------------------------------------------------------------------

def test_at11_pack_conversion_and_rounding(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$108.00"),
                       line("PEN-2001", "3", "box", "$9.60", "$28.80"), subtotal="$136.80"))
    assert r.approvable and r.exceptions == []
    l1, l2 = r.order["lines"]
    assert (l1["base_qty"], l1["base_unit"], l1["line_amount"]) == (20, "ream", "108.00")
    assert (l2["base_qty"], l2["base_unit"], l2["line_amount"]) == (36, "pen", "28.80")
    assert r.order["subtotal"] == "136.80"
    assert {ln["price_source"] for ln in r.order["lines"]} == {"quoted"}
    json.dumps(r.to_json())   # strings and ints only: no floats, no Decimals in the stored report
    assert "136.8" not in json.dumps(r.to_json()).replace("136.80", "")


def test_a_quote_per_base_unit_is_compared_after_conversion(ref):
    """$0.80 per pen on a line ordered in pens is the customer's $9.60 per box."""
    r = run(ref, draft(line("PEN-2001", "36", "pen", "$0.80", "$28.80"), subtotal="$28.80"))
    assert r.approvable
    assert (r.order["lines"][0]["price_source"], r.order["lines"][0]["unit_price"]) == ("quoted", "9.60")


def test_a_quote_stated_per_price_unit_is_read_from_the_arithmetic(ref):
    """2 pens at $9.60 = $1.60 only makes sense as $9.60 per box: that reading is used, and recorded."""
    r = run(ref, draft(line("PEN-2001", "2", "pen", "$9.60", "$1.60")))
    assert r.approvable
    assert check(r, "line.price", 1).detail["quote_basis"] == "price_unit"
    assert r.order["lines"][0]["line_amount"] == "1.60"


# --- AT-10: derived and conflicting prices -------------------------------------------------------------------------

def test_at10_missing_quote_uses_the_authoritative_price_labeled_derived(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton")))
    assert r.approvable
    assert r.order["lines"][0]["price_source"] == "derived" and r.order["lines"][0]["unit_price"] == "54.00"
    assert [w["rule"] for w in r.warnings] == ["line.price_derived"]


def test_at10_conflicting_quote_blocks(ref):
    r = run(ref, draft(line("PAP-1003", "1", "carton", "$68.00", "$68.00"), subtotal="$68.00"))
    assert not r.approvable
    assert blockers(r) == [("PRICE_MISMATCH", 1)]   # a stale quote with correct arithmetic: one blocker, not two
    exc = r.exceptions[0]
    assert exc["detail"] == {"quoted": "68.00", "authoritative": "70.20", "quote_basis": "order_unit"}
    assert r.order["lines"][0]["price_source"] == "authoritative"
    assert r.order["lines"][0]["line_amount"] == "70.20"


def test_an_unreadable_quote_is_unknown_not_pass(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton", "about fifty")))
    assert not r.approvable
    assert check(r, "line.price", 1).outcome == "unknown"


def test_contradictory_quotes_are_a_source_conflict(ref):
    conflicting = F("contradictory", None, [], [{"value": "$54.00", "evidence": []},
                                                {"value": "$50.00", "evidence": []}])
    r = run(ref, draft(line("PAP-1001", "2", "carton", unit_price=conflicting)))
    assert blockers(r) == [("SOURCE_CONFLICT", 1)]


# --- AT-12: unsupported charges ------------------------------------------------------------------------------------

def test_at12_nonzero_freight_blocks_and_zero_is_kept(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton"), charges=[("Freight", "$12.50"), ("Sales tax", "$0.00")]))
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)]
    assert r.exceptions[0]["detail"] == {"charge": "Freight", "amount": "12.50"}
    zero = [c for c in r.checks if c.rule == "charges.amount" and c.outcome == "pass"]
    assert len(zero) == 1 and "kept as evidence" in zero[0].message
    assert r.order["subtotal"] == "108.00"   # the charge is never folded into the subtotal


@pytest.mark.parametrize("amount", ["($5.00)", "-5.00"])
def test_at12_a_discount_blocks(ref, amount):
    r = run(ref, draft(line("PAP-1001", "2", "carton"), charges=[("Discount", amount)]))
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)]


def test_an_unreadable_charge_is_unknown(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton"), charges=[("Freight", "TBD")]))
    assert not r.approvable and check(r, "charges.amount").outcome == "unknown"


def test_non_usd_currency_blocks(ref):
    assert blockers(run(ref, draft(line("PAP-1001", "2", "carton"), currency="EUR"))) == [("UNSUPPORTED_TERMS", None)]
    assert run(ref, draft(line("PAP-1001", "2", "carton"), currency="$")).approvable


# --- TOTAL_MISMATCH: the document's own arithmetic, two steps --------------------------------------------------------

def test_a_wrong_line_amount_is_caught_even_when_the_subtotal_agrees(ref):
    """2 x $54.00 stated as $100.00, subtotal $100.00: the line is wrong although the subtotal matches it."""
    r = run(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$100.00"), subtotal="$100.00"))
    assert blockers(r) == [("TOTAL_MISMATCH", 1)]


def test_a_quantity_written_x2_is_checked_as_2(ref):
    """ADR 0038 (validate-1.4): "x2" is read as 2 in the line and subtotal arithmetic, so a right order passes and a
    wrong amount is still caught."""
    r = run(ref, draft(line("PAP-1001", "x2", "carton", "$54.00", "$108.00"), subtotal="$108.00"))
    assert r.approvable and r.exceptions == [] and r.order["lines"][0]["base_qty"] == 20
    r = run(ref, draft(line("PAP-1001", "x2", "carton", "$54.00", "$100.00"), subtotal="$100.00"))
    assert blockers(r) == [("TOTAL_MISMATCH", 1)]


def test_an_omitted_line_shows_as_a_subtotal_mismatch(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$108.00"),
                       line("PEN-2001", "3", "box", "$9.60", "$28.80"), subtotal="$108.00"))
    assert blockers(r) == [("TOTAL_MISMATCH", None)]
    assert check(r, "order.subtotal_arithmetic").expected == "136.80"


def test_an_unverifiable_subtotal_is_unknown_not_pass(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton"), subtotal="$108.00"))
    assert not r.approvable
    assert check(r, "order.subtotal_arithmetic").outcome == "unknown"
    assert blockers(r) == [("TOTAL_MISMATCH", None)]


# --- AT-13: repeated lines, aggregate stock ------------------------------------------------------------------------

def test_at13_repeated_lines_stay_distinct_and_stock_is_summed(ref):
    d = draft(line("PAP-1001", "40", "carton"), line("PAP-1001", "60", "carton"))
    tight = Facts("snapshot", ref.inventory.as_of, {}, {"PAP-1001": PriceFact("carton", Decimal("54.00"))},
                  {"PAP-1001": 900})
    r = run(ref, d, facts=tight)
    assert [ln["line"] for ln in r.order["lines"]] == [1, 2]            # both source lines kept
    assert [ln["base_qty"] for ln in r.order["lines"]] == [400, 600]
    stock = check(r, "stock.available")
    assert (stock.outcome, stock.expected, stock.observed, stock.lines) == ("fail", 1000, 900, [1, 2])
    assert blockers(r) == [("INSUFFICIENT_STOCK", None)]
    assert r.exceptions[0]["lines"] == [1, 2]


def test_each_line_alone_fits_but_the_sum_does_not(ref):
    facts = Facts("snapshot", ref.inventory.as_of, {}, {"PAP-1001": PriceFact("carton", Decimal("54.00"))},
                  {"PAP-1001": 500})
    r = run(ref, draft(line("PAP-1001", "40", "carton"), line("PAP-1001", "30", "carton")), facts=facts)
    assert blockers(r) == [("INSUFFICIENT_STOCK", None)]


# --- unknown is not pass; blocked checks raise nothing of their own --------------------------------------------------

def test_missing_facts_are_unknown_and_block(ref):
    none = Facts("snapshot", ref.inventory.as_of, {}, None, None)
    r = run(ref, draft(line("PAP-1001", "2", "carton")), facts=none)
    assert not r.approvable
    assert check(r, "line.price", 1).outcome == "unknown" and check(r, "stock.available").outcome == "unknown"
    assert {e["code"] for e in r.exceptions} == {"VALIDATION_STALE"}


def test_checks_behind_an_unresolved_product_are_blocked_not_duplicated(ref):
    r = run(ref, draft(line(desc="pens", qty="2", unit="box")))
    assert not r.approvable
    price = check(r, "line.price", 1)
    assert (price.outcome, price.blocked_by) == ("unknown", "line.product")
    assert blockers(r) == [("AMBIGUOUS_PRODUCT", 1)]
    assert r.order["subtotal"] is None


def test_customer_and_po_and_ship_to(ref):
    r = run(ref, draft(line("PAP-1001", "2", "carton"), po=None, ship_to="1 Nowhere Lane"))
    assert blockers(r) == [("ADDRESS_UNRESOLVED", None), ("PO_MISSING_OR_COLLISION", None)]
    r = run(ref, draft(line("PAP-1001", "2", "carton"), account=None))
    assert ("CUSTOMER_UNRESOLVED", None) in blockers(r)
    assert check(r, "header.ship_to").blocked_by == "header.customer"


# --- requested date ------------------------------------------------------------------------------------------------

def test_requested_dates(ref):
    assert run(ref, draft(line("PAP-1001", "2", "carton"), requested="2026-12-20")).approvable
    past = run(ref, draft(line("PAP-1001", "2", "carton"), requested="2026-12-01"))
    assert past.approvable
    assert [w["rule"] for w in past.warnings] == ["header.requested_date", "line.price_derived"]
    assert [e["severity"] for e in past.exceptions] == ["warning"]
    vague = run(ref, draft(line("PAP-1001", "2", "carton"), requested="next Tuesday"))
    assert blockers(vague) == [("REQUESTED_DATE_UNSUPPORTED", None)]


# --- freshness (SU-04) ---------------------------------------------------------------------------------------------

def test_snapshot_facts_are_stale_after_the_limit(ref):
    d = draft(line("PAP-1001", "2", "carton"))
    assert run(ref, d, age=300).approvable
    stale = run(ref, d, age=301)
    assert not stale.approvable and blockers(stale) == [("VALIDATION_STALE", None)]
    assert check(stale, "facts.freshness").outcome == "fail"


def test_facts_from_another_price_version_are_stale(ref):
    d = draft(line("PAP-1001", "2", "carton"))
    resolution = resolve(ref, d)
    facts = SnapshotFacts(ref).fetch("CUS-1001", ["PAP-1001"])
    facts = replace(facts, versions={**facts.versions, "price_list": "v9"})
    r = validate(ref, {"draft": d, "resolution": resolution.to_json()}, facts, facts.observed_at)
    assert check(r, "facts.versions").outcome == "fail" and not r.approvable


# --- report identity -----------------------------------------------------------------------------------------------

def test_reports_are_versioned_and_deterministic(ref):
    d = draft(line("PAP-1003", "1", "carton", "$68.00"))
    a, b = run(ref, d), run(ref, d)
    assert a.ruleset_version == RULESET_VERSION and a.reference_version == "v1"
    assert sha256_json(a.to_json()) == sha256_json(b.to_json())
    assert [e["key"] for e in a.exceptions] == [e["key"] for e in b.exceptions]


@pytest.mark.parametrize("text, want", [("$1,234.50", "1234.50"), ("(12.50)", "-12.50"), ("54.00", "54.00"),
                                        ("about fifty", "about fifty")])
def test_money_text(text, want):
    assert money_text(text) == want


# --- the measurement (RC1-744, same rules as RC1-743: frozen extractions, no model spend) --------------------------

def test_frozen_spike_extractions_validate_to_the_canonical_answers():
    """36 frozen Haiku-medium dev extractions through resolve + validate, snapshot facts, clock pinned. A change
    that gets any price, amount, subtotal, address or exception wrong, or flips an approvable outcome, fails."""
    out = measure()
    assert out["runs"] == 36
    assert out["lines"] == {"correct": 372}
    assert out["header"] == {"correct": 108}
    assert out["exceptions"] == {"expected": 21, "found": 21, "extra": 0}
    assert out["outcome"] == {"correct": 36}
