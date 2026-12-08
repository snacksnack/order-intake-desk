import subprocess
import sys

from harbor.reference import integrity_problems
from tests.conftest import ROOT


def test_profile_and_counts(ref):
    assert ref.profile.currency == "USD"
    assert ref.profile.money.line_rounding == "half_up"
    assert len(ref.customers) == 3
    assert {c.segment for c in ref.customers} == {"law_firm", "school_district", "dental_group"}
    assert len(ref.active_products) >= 100
    assert any(p.status == "discontinued" for p in ref.products)
    assert integrity_problems(ref) == []


def test_every_active_product_is_priced_and_stocked_for_every_customer(ref):
    for cust in ref.customers:
        for prod in ref.active_products:
            assert ref.price(cust.id, prod.sku).price_unit == prod.price_unit
    assert all(ref.on_hand(p.sku) >= 0 for p in ref.active_products)


def test_overlapping_descriptions_make_lookup_nontrivial(ref):
    blue_pens = [p.sku for p in ref.active_products if p.category == "writing" and "blue ink" in p.description]
    assert len(blue_pens) >= 4
    letter_white = [p for p in ref.active_products if "letter 8.5x11" in p.description and "white" in p.description]
    assert len(letter_white) >= 4


def test_integrity_catches_broken_references(ref):
    broken = ref.model_copy(update={
        "products": ref.products + [ref.products[0]],
        "customer_items": ref.customer_items + [ref.customer_items[0].model_copy(update={"sku": "NOPE-1"})],
        "prices": [p for p in ref.prices if p.sku != "PAP-1001"],
    })
    problems = "\n".join(integrity_problems(broken))
    assert "duplicate SKU" in problems
    assert "unknown customer or SKU" in problems
    assert "no price for active PAP-1001" in problems


def test_generated_reference_files_are_current():
    result = subprocess.run([sys.executable, "scripts/gen_reference.py", "--check"], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
