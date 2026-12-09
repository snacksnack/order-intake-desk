"""The spike scorer: normalization is lenient on formatting and strict on meaning."""

from scripts.spike import matches


def test_money_quantity_and_unit_normalization():
    assert matches("unit_price", "54.00", "$54.00")
    assert not matches("unit_price", "68.00", "$70.20")
    assert matches("quantity", "2", "two") and matches("quantity", "10", "10")
    assert matches("unit", "boxes", "box") and matches("unit", "cases", "case")
    assert not matches("unit", "cases", "box")


def test_codes_keep_leading_zeros_and_addresses_match_by_fragment():
    assert matches("po_number", "000452", "000452")
    assert not matches("po_number", "000452", "452")
    gold = {"contains_all": ["200 Wharf Street, Suite 1400", "Port Calder, MA 01999"]}
    assert matches("ship_to", gold, "Whitlock & Marsh LLP, 200 Wharf Street, Suite 1400, Port Calder, MA 01999")
    assert not matches("ship_to", gold, "200 Wharf Street")
