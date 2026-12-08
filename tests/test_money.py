from decimal import Decimal
from fractions import Fraction

import pytest

from harbor.money import (
    DocLine,
    MoneyError,
    check_document_arithmetic,
    format_price,
    line_amount,
    parse_amount,
    parse_unit_price,
    round_half_up_cents,
    subtotal,
    within_tolerance,
)
from harbor.units import normalize


def test_prd_example_reproduces_136_80(ref):
    """AT-11: two cartons of paper and three boxes of pens for the law firm."""
    paper, pens = ref.product("PAP-1001"), ref.product("PEN-2001")
    reams = normalize(paper, "carton", Decimal("2"))
    pen_qty = normalize(pens, "box", Decimal("3"))
    assert (reams.base_qty, pen_qty.base_qty) == (20, 36)
    paper_price = ref.price("CUS-1001", "PAP-1001").unit_price
    pen_price = ref.price("CUS-1001", "PEN-2001").unit_price
    assert (paper_price, pen_price) == (Decimal("54.00"), Decimal("9.60"))
    lines = [line_amount(paper_price, paper.price_unit_size, reams.base_qty),
             line_amount(pen_price, pens.price_unit_size, pen_qty.base_qty)]
    assert lines == [Decimal("108.00"), Decimal("28.80")]
    assert subtotal(lines) == Decimal("136.80")


@pytest.mark.parametrize("exact, cents", [
    (Fraction(21678, 1000), "21.68"),
    (Fraction(1, 200), "0.01"),        # exactly half a cent rounds up
    (Fraction(449, 100000), "0.00"),
    (Fraction(-1, 200), "-0.01"),      # halves round away from zero
    (Fraction(10, 3), "3.33"),
])
def test_half_up_rounding(exact, cents):
    assert round_half_up_cents(exact) == Decimal(cents)


def test_intermediate_conversion_is_not_rounded():
    # $9.99 per box of 12, five pens: 4.1625 exactly, rounded once to 4.16. Rounding the per-pen price first
    # (0.83 x 5 = 4.15) would drift.
    assert line_amount(Decimal("9.99"), 12, 5) == Decimal("4.16")


def test_no_float_drift_across_many_lines():
    amounts = [line_amount(Decimal("0.10"), 1, 1) for _ in range(1000)]
    assert subtotal(amounts) == Decimal("100.00")


@pytest.mark.parametrize("bad", ["1.23456", "1e2", "12,00", "", "abc", "1.2.3"])
def test_unit_price_rejects_unsupported_text(bad):
    with pytest.raises(MoneyError):
        parse_unit_price(bad)


def test_floats_are_refused():
    with pytest.raises(MoneyError):
        parse_unit_price(9.6)  # type: ignore[arg-type]
    with pytest.raises(MoneyError):
        line_amount(9.6, 12, 36)  # type: ignore[arg-type]


def test_precision_is_rejected_not_truncated():
    assert parse_unit_price("0.3613") == Decimal("0.3613")
    with pytest.raises(MoneyError):
        parse_amount("21.678")
    with pytest.raises(MoneyError):
        subtotal([Decimal("1.005")])


def test_total_tolerance_and_price_format():
    assert within_tolerance(Decimal("136.80"), Decimal("136.81"))
    assert not within_tolerance(Decimal("136.80"), Decimal("136.82"))
    assert [format_price(Decimal(x)) for x in ("54", "9.6", "0.3613", "0.3600")] == ["54.00", "9.60", "0.3613", "0.36"]


def _line(n, qty, price, amount, **kw):
    return DocLine(n, Decimal(qty), Decimal(price) if price else None, Decimal(amount) if amount else None, **kw)


def test_line_arithmetic_is_checked_before_the_subtotal():
    """Review finding: "2 x $10 = $30; subtotal $30" must not pass because the subtotal agrees with the line."""
    issues = check_document_arithmetic([_line(1, "2", "10.00", "30.00")], Decimal("30.00"))
    assert [(i.code, i.line, i.calculated) for i in issues] == [("TOTAL_MISMATCH", 1, Decimal("20.00"))]


def test_subtotal_reconciles_against_stated_lines():
    lines = [_line(1, "2", "54.00", "108.00"), _line(2, "3", "9.60", "28.80")]
    assert check_document_arithmetic(lines, Decimal("136.80")) == []
    omitted = check_document_arithmetic(lines, Decimal("146.80"))  # e.g. a line missing from the extraction
    assert [(i.line, i.calculated) for i in omitted] == [(None, Decimal("136.80"))]


def test_document_arithmetic_is_separate_from_authoritative_pricing():
    # LF-03: a stale $68.00 quote with correct arithmetic passes here; PRICE_MISMATCH handles the stale price.
    assert check_document_arithmetic([_line(1, "1", "68.00", "68.00")], Decimal("68.00")) == []


def test_mixed_units_and_unverifiable_subtotals():
    # 3 boxes of 12 at $0.80 per pen = $28.80
    assert check_document_arithmetic([_line(1, "3", "0.80", "28.80", qty_unit_size=12)], Decimal("28.80")) == []
    # A line with no price and no amount makes a stated subtotal unverifiable, which is not a pass.
    issues = check_document_arithmetic([_line(1, "2", None, None)], Decimal("10.00"))
    assert [i.line for i in issues] == [None]
    # Half-cent tolerance: other rounding conventions within a cent are not blocked.
    assert check_document_arithmetic([_line(1, "3", "0.3613", "1.08")], None) == []
