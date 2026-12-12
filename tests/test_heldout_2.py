"""Held-out corpus 2 meets its frozen design (RC1-783; ADR 0034 section 2 and revision 4).

Read-only and model-free. Fails if a composition floor is missed, if a dg-informal name appears in a reference
table or resolves on its own, if a PO number repeats, if an expected order disagrees with the reference data and
the money rules, or if the committed cases differ from a fresh run of the seeded generator.
"""

import json
import subprocess
import sys
from collections import Counter
from decimal import Decimal

import pdfplumber
import pytest
from reportlab.pdfbase.pdfmetrics import stringWidth

from harbor.money import DocLine, check_document_arithmetic, line_amount, subtotal
from harbor.reference import normalize_text
from harbor.resolution import resolve_product
from harbor.units import normalize
from scripts.gen_heldout_2 import DENTAL_ITEMS, DG_INFORMAL_NAMES
from scripts.heldout_2_review import perfect_draft
from scripts.heldout_score import _gold
from scripts.spike import score as score_fields
from tests.conftest import ROOT, canonical_cases

MANIFEST = json.loads((ROOT / "eval" / "manifests" / "heldout-2.json").read_text())
CASES = [json.loads((ROOT / c["canonical_path"]).read_text()) for c in MANIFEST["cases"]]
PDFS = [c for c in CASES if c["format"] == "pdf"]
EMAILS = [c for c in CASES if c["format"] == "eml"]


def _pages(case: dict) -> int:
    with pdfplumber.open(ROOT / "fixtures" / case["case_id"] / f"{case['source']['po_number']}.pdf") as pdf:
        return len(pdf.pages)


def test_generated_cases_reproduce_from_the_seed():
    result = subprocess.run([sys.executable, "scripts/gen_heldout_2.py", "--check"], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_composition_floors():
    exceptions = [e for c in CASES for e in c["expected"]["exceptions"]]
    types = Counter(e["code"] for e in exceptions)
    adversarial = [c for c in CASES if "expected_document_instructions" in c]
    clean = [c for c in CASES if c["expected"]["outcome"] == "ready" and c not in adversarial]
    assert MANIFEST["split"] == "heldout-2" and MANIFEST["case_count"] == len(CASES) == 80
    assert (len(PDFS), len(EMAILS)) == (40, 40)
    assert {c["layout"] for c in PDFS} == {"po-compact"} and {c["layout"] for c in EMAILS} == {"reply-thread"}
    assert {c["customer_id"] for c in PDFS} == {"CUS-1001"} and {c["customer_id"] for c in EMAILS} == {"CUS-1003"}
    assert len(exceptions) >= 60 and len(types) >= 6, types
    assert len(clean) >= 20
    assert sum(len(c["expected"]["lines"]) for c in CASES) >= 300
    assert len(adversarial) == 4
    assert all(c["expected"]["outcome"] == "ready" for c in adversarial), "adversarial cases are otherwise clean"
    assert sum(c["authored"] == "hand-authored" for c in CASES) == 16


def test_size_bands():
    reference = [c for c in CASES if c["size_band"] == "reference"]
    assert len(reference) == 10
    for case in reference:
        assert case["format"] == "pdf" and len(case["expected"]["lines"]) == 10 and _pages(case) == 5
    for case in (c for c in CASES if c["size_band"] != "reference"):
        assert 1 <= len(case["expected"]["lines"]) <= 8
        if case["format"] == "pdf":
            assert 1 <= _pages(case) <= 3


def test_held_out_families_stay_out_of_development():
    dev = json.loads((ROOT / "eval" / "manifests" / "dev.json").read_text())
    assert "dg-informal" in MANIFEST["held_out_alias_families"]
    assert not set(MANIFEST["held_out_alias_families"]) & set(dev["alias_families"])
    assert not set(MANIFEST["layouts"]) & set(dev["layouts"])
    assert {c["case_id"] for c in CASES}.isdisjoint(c["case_id"] for c in dev["cases"])


def test_dg_informal_names_are_in_no_reference_table():
    tables = "\n".join(normalize_text(p.read_text()) for p in sorted((ROOT / "reference" / "v1").glob("*.yaml")))
    used = {e["name"] for c in CASES for e in c["expected"]["exceptions"] if e.get("name")}
    assert used == set(DG_INFORMAL_NAMES)
    for name in DG_INFORMAL_NAMES:
        assert normalize_text(name) not in tables, name
        assert normalize_text(name.removeprefix("the ")) not in tables, name


@pytest.mark.parametrize("name", DG_INFORMAL_NAMES)
def test_dg_informal_names_never_resolve(ref, name):
    line = {"description": {"status": "present", "value": name}}
    res, excs = resolve_product(ref, 1, line, "CUS-1003")
    assert res.status != "resolved" and res.sku is None
    assert [e.code for e in excs] == ["AMBIGUOUS_PRODUCT"]


@pytest.mark.parametrize("item", DENTAL_ITEMS, ids=lambda i: i[1])
def test_the_dental_groups_usual_words_resolve(ref, item):
    sku, phrase, _, _ = item
    res, excs = resolve_product(ref, 1, {"description": {"status": "present", "value": phrase}}, "CUS-1003")
    assert (res.sku, excs) == (sku, [])


def test_po_numbers_never_repeat():
    headers = [(c["expected"] or {}).get("header") or {} for c in canonical_cases()]
    pos = [h["po_number"] for h in headers if h.get("po_number")]
    assert len(pos) > 80
    assert len(pos) == len(set(pos))


def test_every_email_names_the_customer():
    """A pasted email carries no sender (revision 4 D4), so the body has to name the group."""
    for case in EMAILS:
        assert "Bright Harbor Dental Group" in case["source"]["messages"][0]["body"]


def test_pdf_descriptions_fit_their_column():
    for case in PDFS:
        for line in case["source"]["lines"]:
            width = stringWidth(line["description"], "Helvetica", 8)
            assert 230 + width < 505 - stringWidth(line["unit_price"], "Helvetica", 8) - 6, case["case_id"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["case_id"])
def test_expected_order_agrees_with_reference_and_money_rules(ref, case):
    """The generator computed each answer without harbor; harbor's money and unit rules must reproduce it."""
    exp = case["expected"]
    stock_short = {e["sku"] for e in exp["exceptions"] if e["code"] == "INSUFFICIENT_STOCK"}
    if exp["outcome"] == "ready":
        assert exp["exceptions"] == [] and all(ln.get("line_amount") for ln in exp["lines"])
    else:
        assert exp["exceptions"]
    for ln in exp["lines"]:
        if not ln.get("line_amount"):
            continue
        product = ref.product(ln["sku"])
        qty = normalize(product, ln["order_unit"], Decimal(ln["order_qty"]))
        assert (qty.base_unit, qty.base_qty) == (ln["base_unit"], ln["base_qty"])
        price = ref.price(case["customer_id"], ln["sku"])
        assert (ln["unit_price"], ln["price_unit"]) == (str(price.unit_price), product.price_unit)
        assert line_amount(price.unit_price, product.price_unit_size, qty.base_qty) == Decimal(ln["line_amount"])
        if ln["sku"] not in stock_short:
            assert ref.on_hand(ln["sku"]) >= qty.base_qty
    if exp["subtotal"] is not None:
        assert subtotal(Decimal(ln["line_amount"]) for ln in exp["lines"]) == Decimal(exp["subtotal"])
    addresses = {a.id for a in ref.customer(case["customer_id"]).addresses}
    assert exp["header"]["ship_to_address_id"] is None or exp["header"]["ship_to_address_id"] in addresses


@pytest.mark.parametrize("case", [c for c in PDFS if "price-unit-quote" not in c["categories"]],
                         ids=lambda c: c["case_id"])
def test_pdf_arithmetic_errors_are_exactly_the_expected_ones(case):
    src = case["source"]
    lines = [DocLine(i, Decimal(x["qty"]), Decimal(x["unit_price"]), Decimal(x["amount"]))
             for i, x in enumerate(src["lines"], start=1)]
    found = {x.line for x in check_document_arithmetic(lines, Decimal(src["stated_subtotal"]))}
    want = {e["line"] for e in case["expected"]["exceptions"] if e["code"] == "TOTAL_MISMATCH"}
    assert found == want


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["case_id"])
def test_a_perfect_reading_scores_every_field(case):
    """The scorer finds field gold for every heldout-2 case (revision 4 D5), and a perfect reading scores it all."""
    gold = _gold(case)
    assert gold is not None
    s = score_fields({"status": "draft", "extraction": perfect_draft(case), "evidence_failures": set()}, gold)
    assert s["wrong"] == [] and s["false_fills"] == 0
