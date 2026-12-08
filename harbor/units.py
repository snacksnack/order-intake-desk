"""Quantity normalization against a product's explicit packaging (PRD 3.1, EX-06).

A unit means only what the selected product's catalog packaging says it means. There is no universal "case"
or "box". The result must be a positive whole number of base units within the profile limit.
"""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from harbor.reference import Product

MAX_BASE_UNITS_PER_LINE = 100_000


class QuantityError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code  # an exception code from PRD section 9


@dataclass(frozen=True)
class NormalizedQuantity:
    order_unit: str
    order_qty: Decimal
    base_unit: str
    base_qty: int


def normalize(product: Product, unit: str, qty: Decimal,
              max_base_units: int = MAX_BASE_UNITS_PER_LINE) -> NormalizedQuantity:
    if isinstance(qty, float) or not isinstance(qty, Decimal):
        raise QuantityError("INVALID_QUANTITY", "quantity must be a Decimal")
    pack = product.pack(unit)
    if pack is None:
        raise QuantityError("UNKNOWN_UNIT", f"{product.sku} has no packaging unit {unit!r}")
    if qty <= 0:
        raise QuantityError("INVALID_QUANTITY", f"quantity {qty} is not positive")
    if qty != qty.to_integral_value() and not pack.allow_fractional:
        raise QuantityError("INVALID_QUANTITY", f"fractional {pack.unit} is not supported for {product.sku}")
    base = Fraction(qty) * pack.base_units
    if base.denominator != 1:
        raise QuantityError("INVALID_QUANTITY", f"{qty} {pack.unit} is not a whole number of {product.base_unit}")
    if base > max_base_units:
        raise QuantityError("INVALID_QUANTITY", f"{int(base)} {product.base_unit} exceeds the {max_base_units} limit")
    return NormalizedQuantity(pack.unit, qty, product.base_unit, int(base))
