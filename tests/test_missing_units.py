"""Lines with no unit written, and when the quantity is checked (RC1-812, ADR 0044). Pure, no database, no model.

The case tests use the lines R3 recorded for heldout-3 cases DG-212, 239, 264, 286, 293 and the five informal-name
cases (DG-207, 215, 221, 268, 277), as the model read them. Those cases are exposed for the unit and quantity rule
(Gate 0 change log, 2026-12-13); heldout-3 is not rescored.
"""

from decimal import Decimal

import pytest

from harbor.reference import load_reference
from harbor.resolution import check_quantity, pack_count_unit, resolve
from harbor.validation import Facts, PriceFact
from tests.test_extraction import F
from tests.test_validation import blockers, check, draft, line, run

BHD = {"account": "BHD-311", "po": "BHD-PO-3258", "ship_to": "Bright Harbor Dental - Westside, 702 Mill Road, Unit B"}


@pytest.fixture(scope="module")
def ref():
    return load_reference("v1")


def bhd(*lines):
    return draft(*lines, **BHD)


def line_codes(report, n):
    return sorted((e["code"], e["field"]) for e in report.exceptions if e["line"] == n)


def pick(sku, line_no=1):
    return {"kind": "product", "line": line_no, "sku": sku, "reason": "customer confirmed", "evidence": "reply"}


# --- the ticket's cases, as R3 recorded them --------------------------------------------------------------------------

def test_dg212_a_pack_count_names_the_case(ref):
    """E3 "Patient bibs, 500 ct, ×6": MED-9202's case is 500 bibs, so the line is 6 cases. A clean order in R3's
    answers, held by UNKNOWN_UNIT in R3."""
    r = run(ref, bhd(line(desc="Patient bibs, 500 ct", qty="×6")))
    ln = r.order["lines"][0]
    assert (ln["sku"], ln["order_unit"], ln["order_qty"], ln["base_qty"]) == ("MED-9202", "case", "6", 3000)
    assert (ln["unit_price"], ln["price_unit"], ln["line_amount"]) == ("34.20", "case", "205.20")
    assert line_codes(r, 1) == [] and r.approvable


def test_dg239_no_unit_blocks_and_stock_is_short_at_its_floor(ref):
    """E1 "qty: x12" of medium gloves: no unit, so UNKNOWN_UNIT (PRD 3.1). 12 of any GLV-7102 pack is at least 12
    boxes, and 4 are on hand, so INSUFFICIENT_STOCK is raised now, not after the unit question."""
    r = run(ref, bhd(line(desc="Nitrile exam gloves, medium", qty="x12")))
    assert line_codes(r, 1) == [("UNKNOWN_UNIT", "unit")]
    stock = check(r, "stock.available")
    assert (stock.outcome, stock.code, stock.expected, stock.observed) == ("fail", "INSUFFICIENT_STOCK", 12, 4)
    assert ("INSUFFICIENT_STOCK", None) in blockers(r)


def test_dg286_a_quantity_that_is_not_a_count_is_invalid_and_the_unit_still_missing(ref):
    """F2 "Patient bibs, qty: 2 x 500": two numbers, not one count (Q-E). The 500 in the quantity is never read as a
    pack count. Both blockers are shown."""
    r = run(ref, bhd(line(desc="appointment cards", qty="4", unit="boxes"), line(desc="Patient bibs", qty="2 x 500"),
                     line(desc="bottled water", qty="5", unit="cases")))
    assert line_codes(r, 2) == [("INVALID_QUANTITY", "quantity"), ("UNKNOWN_UNIT", "unit")]
    assert check(r, "stock.available", None) is not None
    assert all(c.outcome != "fail" for c in r.checks if c.rule == "stock.available")   # no floor: not a count


def test_dg264_the_quantity_is_checked_without_a_product(ref):
    """F4 "Copy paper, qty: 8.5 x 11": the product is ambiguous and the quantity is not a count, each on its own."""
    r = run(ref, bhd(line(desc="large gloves", qty="3", unit="boxes"), line(desc="Copy paper", qty="8.5 x 11"),
                     line(desc="table paper", qty="2", unit="cases"),
                     line(desc="foaming hand soap", qty="3", unit="refills")))
    assert line_codes(r, 2) == [("AMBIGUOUS_PRODUCT", "sku"), ("INVALID_QUANTITY", "quantity")]


def test_dg293_a_unit_the_model_left_out_stays_a_block(ref):
    """"1 refill of foaming hand soap": the draft has no unit. Rules read draft fields, not evidence quotes, so the
    line blocks; the reviewer corrects the unit. The floor (1 refill) fits stock, so stock waits for the unit."""
    r = run(ref, bhd(line(desc="coffee pods", qty="4", unit="cases"), line(desc="foaming hand soap", qty="1")))
    assert line_codes(r, 2) == [("UNKNOWN_UNIT", "unit")]
    soap = next(c for c in r.checks if c.rule == "stock.available" and c.sku == "BRK-7008")
    assert soap.outcome == "unknown"


@pytest.mark.parametrize("case, desc, unit", [
    ("DG-207", "pink sticky notes", "packs"),
    ("DG-215", "K-cups", "boxes"),
    ("DG-221", "paper bibs", "cases"),
    ("DG-268", "purple gloves, size S", "boxes"),
    ("DG-277", "the blue gloves", "boxes"),
])
def test_informal_names_keep_at07_on_the_resolvers_candidates(ref, case, desc, unit):
    """An informal name with a unit: some text-search candidate lacks the unit, so UNKNOWN_UNIT stays beside
    AMBIGUOUS_PRODUCT (AT-07, ADR 0044 decision 6). DG-215 and DG-268 also repeat a product on another line
    (RC1-813); that is not why the unit blocks, so the other line is left out here."""
    r = run(ref, bhd(line(desc=desc, qty="3", unit=unit)))
    assert line_codes(r, 1) == [("AMBIGUOUS_PRODUCT", "sku"), ("UNKNOWN_UNIT", "unit")]


def test_choosing_a_product_that_has_the_unit_clears_it(ref):
    res = resolve(ref, bhd(line(desc="the blue gloves", qty="3", unit="boxes")), selections=[pick("GLV-7101")])
    assert (res.lines[0].order_unit, res.lines[0].base_qty) == ("box", 3) and res.exceptions == []


# --- the pack count: narrow on purpose --------------------------------------------------------------------------------

@pytest.mark.parametrize("desc", ["Patient bibs, 500 ct", "Patient bibs 500ct", "Patient bibs, 500 count",
                                  "Patient bibs, 500-count", "Patient bibs, 500 CT"])
def test_written_pack_count_forms(ref, desc):
    assert pack_count_unit(ref.product("MED-9202"), desc) == ("case", 500)


@pytest.mark.parametrize("desc, expected", [
    ("Patient bibs", (None, None)),                       # no count
    ("Patient bibs, 250 ct", (None, 250)),                # a count no packaging has
    ("Patient bibs, 500 per case", (None, None)),         # not one of the three forms
    ("Patient bibs, 13x18 in", (None, None)),             # a dimension, not a count
])
def test_what_is_not_a_pack_count(ref, desc, expected):
    assert pack_count_unit(ref.product("MED-9202"), desc) == expected


def test_a_count_that_matches_no_packaging_blocks_and_says_why(ref):
    res = resolve(ref, bhd(line(desc="Patient bibs, 250 ct", qty="6")))
    (e,) = res.exceptions
    assert (e.code, e.detail) == ("UNKNOWN_UNIT", {"unit": None, "count": 250}) and "250 ct" in e.message


def test_a_written_unit_wins_over_a_count(ref):
    res = resolve(ref, bhd(line(desc="Patient bibs, 500 ct", qty="6", unit="bibs")))
    assert (res.lines[0].order_unit, res.lines[0].base_qty, res.exceptions) == ("bib", 6, [])


# --- the quantity, with or without a product --------------------------------------------------------------------------

@pytest.mark.parametrize("qty, ok", [("6", True), ("x12", True), ("2.5", True), ("2 x 500", False),
                                     ("8.5 x 11", False), ("3-4", False), ("0", False), ("-2", False)])
def test_check_quantity_is_product_independent(qty, ok):
    value, exc = check_quantity(1, F("present", qty, []))
    assert (exc is None) is ok and (value is not None) is ok


def test_an_ambiguous_quantity_on_an_unresolved_line_is_invalid(ref):
    """The DG-290 shape: "10 reams: 10x", quantity read ambiguous, product ambiguous. Same as on a resolved line."""
    r = run(ref, bhd(line(desc="Copy paper, letter", unit="reams", quantity=F("ambiguous", None, []))))
    assert ("INVALID_QUANTITY", "quantity") in line_codes(r, 1)
    assert "No single quantity given" in next(e["message"] for e in r.exceptions if e["code"] == "INVALID_QUANTITY")


def test_a_contradictory_quantity_stays_a_source_conflict(ref):
    for desc in ("Copy paper", "Nitrile exam gloves, medium"):        # unresolved, then resolved
        r = run(ref, bhd(line(desc=desc, unit="boxes", quantity=F("contradictory", None, []))))
        assert ("SOURCE_CONFLICT", "quantity") in line_codes(r, 1)
        assert ("INVALID_QUANTITY", "quantity") not in line_codes(r, 1)


def test_a_valid_quantity_on_an_unresolved_line_still_waits_for_the_product(ref):
    r = run(ref, bhd(line(desc="Copy paper", qty="3", unit="cartons")))
    q = check(r, "line.quantity", 1)
    assert (q.outcome, q.blocked_by) == ("unknown", "line.product")


# --- the stock floor: a missing unit only -----------------------------------------------------------------------------

def facts(ref, sku, have):
    return Facts("snapshot", ref.inventory.as_of, {}, {sku: PriceFact(ref.product(sku).price_unit, Decimal("9.31"))},
                 {sku: have})


def test_the_floor_is_summed_with_other_lines_of_the_sku(ref):
    d = bhd(line(desc="Nitrile exam gloves, medium", qty="3", unit="boxes"),
            line(desc="Nitrile exam gloves, medium", qty="2"))
    short = run(ref, d, facts=facts(ref, "GLV-7102", 4))
    assert (check(short, "stock.available").outcome, check(short, "stock.available").expected) == ("fail", 5)
    enough = run(ref, d, facts=facts(ref, "GLV-7102", 5))
    assert check(enough, "stock.available").outcome == "unknown"


def test_no_floor_for_a_written_unit_the_catalog_lacks(ref):
    """"12 gloves" of a product sold by the box: a glove may be less than a box, so 12 is no floor."""
    r = run(ref, bhd(line(desc="Nitrile exam gloves, medium", qty="12", unit="gloves")),
            facts=facts(ref, "GLV-7102", 4))
    assert check(r, "stock.available").outcome == "unknown"


def test_a_product_dependent_quantity_error_still_comes_from_the_packaging(ref):
    """Fractional packs need the product and unit, so they are judged after both (LF-206's shape)."""
    res = resolve(ref, draft(line("DSK-8006", "2.5", "ruler")))
    (e,) = res.exceptions
    assert (e.code, e.field, e.detail) == ("INVALID_QUANTITY", "quantity", {"quantity": "2.5"})
