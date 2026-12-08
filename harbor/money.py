"""Decimal money rules for the v1 profile (PRD 3.1, 13).

Prices are exact decimals with at most four places; line amounts and the subtotal have two. Intermediate pack
conversions are exact fractions and are never rounded. Each final line amount is rounded half-up to the cent
once, and the subtotal is the sum of the rounded lines. Binary floats are refused everywhere.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

UNIT_PRICE_PLACES = 4
AMOUNT_PLACES = 2
_PLAIN = re.compile(r"^-?\d+(\.\d+)?$")
_CENT = Decimal("0.01")


class MoneyError(ValueError):
    """A value that cannot be represented under the profile. Rejected, never truncated."""


def parse_decimal(value: str | Decimal | int, *, max_places: int, field: str = "value") -> Decimal:
    if isinstance(value, float | bool):
        raise MoneyError(f"{field}: binary floats are not accepted ({value!r})")
    text = str(value).strip()
    if not _PLAIN.match(text):
        raise MoneyError(f"{field}: not a plain decimal ({value!r})")
    places = len(text.split(".")[1]) if "." in text else 0
    if places > max_places:
        raise MoneyError(f"{field}: {places} decimal places exceeds the supported {max_places} ({value!r})")
    return Decimal(text)


def parse_unit_price(value: str | Decimal | int, field: str = "unit_price") -> Decimal:
    price = parse_decimal(value, max_places=UNIT_PRICE_PLACES, field=field)
    if price < 0:
        raise MoneyError(f"{field}: negative price ({value!r})")
    return price


def parse_amount(value: str | Decimal | int, field: str = "amount") -> Decimal:
    return parse_decimal(value, max_places=AMOUNT_PLACES, field=field)


def round_half_up_cents(exact: Fraction) -> Decimal:
    """Round an exact value to cents, halves away from zero."""
    sign = -1 if exact < 0 else 1
    scaled = abs(exact) * 100
    cents = int(scaled)
    if scaled - cents >= Fraction(1, 2):
        cents += 1
    return (Decimal(sign * cents) / 100).quantize(_CENT)


def line_amount(unit_price: Decimal, price_unit_size: int, base_qty: int) -> Decimal:
    """Amount for base_qty base units priced at unit_price per price unit of price_unit_size base units."""
    if isinstance(unit_price, float) or not isinstance(unit_price, Decimal):
        raise MoneyError("unit_price must be a Decimal")
    if price_unit_size <= 0 or base_qty < 0:
        raise MoneyError("price unit size must be positive and quantity non-negative")
    return round_half_up_cents(Fraction(unit_price) * base_qty / price_unit_size)


def subtotal(amounts: Iterable[Decimal]) -> Decimal:
    total = Decimal("0.00")
    for amount in amounts:
        if amount != amount.quantize(_CENT):
            raise MoneyError(f"line amount {amount} is not rounded to cents")
        total += amount
    return total.quantize(_CENT)


def within_tolerance(stated: Decimal, calculated: Decimal, tolerance: Decimal = _CENT) -> bool:
    return abs(stated - calculated) <= tolerance


def format_amount(amount: Decimal) -> str:
    return f"{amount.quantize(_CENT)}"


def format_price(price: Decimal) -> str:
    """Canonical price text: two to four places, trailing zeros past the cent removed."""
    text = f"{price.quantize(Decimal('0.0001'))}"
    whole, frac = text.split(".")
    return f"{whole}.{frac.rstrip('0').ljust(AMOUNT_PLACES, '0')}"


# ---------- Document arithmetic (Gate 0 section 2) ----------
# These checks use only what the document states. They are separate from authoritative pricing: a stale quote
# with correct arithmetic passes here and is caught as PRICE_MISMATCH elsewhere.

LINE_TOLERANCE = _CENT


@dataclass(frozen=True)
class DocLine:
    """One line as the document states it. Sizes convert the stated quantity unit and the stated price unit to
    a common base when they differ (e.g. 3 boxes at $0.80 per pen); both default to 1 for same-unit lines."""

    line: int
    qty: Decimal
    quoted_price: Decimal | None
    stated_amount: Decimal | None
    qty_unit_size: int = 1
    price_unit_size: int = 1


@dataclass(frozen=True)
class ArithmeticIssue:
    code: str  # always TOTAL_MISMATCH: PRD section 9 covers omitted lines, units and arithmetic
    line: int | None
    stated: Decimal
    calculated: Decimal


def document_line_amount(line: DocLine) -> Decimal | None:
    if line.quoted_price is None:
        return None
    exact = Fraction(line.qty) * line.qty_unit_size * Fraction(line.quoted_price) / line.price_unit_size
    return round_half_up_cents(exact)


def check_document_arithmetic(lines: list[DocLine], stated_subtotal: Decimal | None) -> list[ArithmeticIssue]:
    """Check each stated line amount against quantity x quoted price, then reconcile the stated subtotal.

    A line with no stated amount contributes its calculated amount to the reconciliation; a line with neither a
    quoted price nor a stated amount cannot be reconciled, so a stated subtotal is then unverifiable and reported.
    """
    issues: list[ArithmeticIssue] = []
    running = Decimal("0.00")
    verifiable = True
    for line in lines:
        calculated = document_line_amount(line)
        if line.stated_amount is not None and calculated is not None:
            if not within_tolerance(line.stated_amount, calculated, LINE_TOLERANCE):
                issues.append(ArithmeticIssue("TOTAL_MISMATCH", line.line, line.stated_amount, calculated))
        amount = line.stated_amount if line.stated_amount is not None else calculated
        if amount is None:
            verifiable = False
        else:
            running += amount
    if stated_subtotal is not None:
        if not verifiable or not within_tolerance(stated_subtotal, running):
            issues.append(ArithmeticIssue("TOTAL_MISMATCH", None, stated_subtotal, running))
    return issues
