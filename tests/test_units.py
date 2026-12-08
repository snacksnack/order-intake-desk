from decimal import Decimal

import pytest

from harbor.reference import Product
from harbor.units import QuantityError, normalize


def test_pack_conversion_uses_the_products_own_packaging(ref):
    assert normalize(ref.product("PEN-2001"), "case", Decimal("2")).base_qty == 288
    assert normalize(ref.product("PAP-1004"), "carton", Decimal("1")).base_qty == 5  # ledger cartons hold 5


def test_case_is_not_universal(ref):
    """PRD 5.2: a "case" of PEN-2004 is undefined, so there is no conversion to infer."""
    with pytest.raises(QuantityError) as err:
        normalize(ref.product("PEN-2004"), "case", Decimal("2"))
    assert err.value.code == "UNKNOWN_UNIT"


@pytest.mark.parametrize("qty", ["0", "-1", "1.5"])
def test_invalid_quantities(ref, qty):
    with pytest.raises(QuantityError) as err:
        normalize(ref.product("PAP-1001"), "carton", Decimal(qty))
    assert err.value.code == "INVALID_QUANTITY"


def test_base_unit_ceiling(ref):
    with pytest.raises(QuantityError) as err:
        normalize(ref.product("PEN-2001"), "case", Decimal("700"))  # 100,800 pens
    assert err.value.code == "INVALID_QUANTITY"


def test_fractional_pack_only_where_the_catalog_allows():
    product = Product(sku="T-1", description="t", category="t", base_unit="sheet", price_unit="pad", list_price="1.00",
                      status="active", packaging=[{"unit": "sheet", "base_units": 1},
                                                  {"unit": "pad", "base_units": 50, "allow_fractional": True}])
    assert normalize(product, "pad", Decimal("1.5")).base_qty == 75
    with pytest.raises(QuantityError):
        normalize(product, "pad", Decimal("0.01"))  # half a sheet is not a whole base unit
