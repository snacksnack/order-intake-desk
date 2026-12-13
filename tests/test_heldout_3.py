"""Held-out corpus 3 meets its plan (RC1-809; ADR 0041, docs/rc1-809-inventory.md section 4).

Read-only and model-free. Fails if a composition floor is missed, if an edge phrase is not in its document verbatim
or the phrase file changed, if an informal name appears in a reference table or resolves on its own, if a PO number
repeats in any split, if an expected order disagrees with the reference data and the money rules, or if the
committed cases differ from a fresh run of the seeded generator.
"""

import email
import hashlib
import json
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from email.policy import default

import pdfplumber
import pytest
from reportlab.pdfbase.pdfmetrics import stringWidth

from harbor.money import DocLine, check_document_arithmetic, line_amount, subtotal
from harbor.reference import normalize_text
from harbor.resolution import resolve_product
from harbor.units import normalize
from scripts.gen_heldout_3 import INFORMAL_KEYS, PHRASES, REJECTED, SPARES_UNUSED, P
from scripts.heldout_2_review import perfect_draft
from scripts.heldout_score import _gold
from scripts.spike import score as score_fields
from tests.conftest import ROOT, canonical_cases

MANIFEST = json.loads((ROOT / "eval" / "manifests" / "heldout-3.json").read_text())
CASES = [json.loads((ROOT / c["canonical_path"]).read_text()) for c in MANIFEST["cases"]]
PDFS = [c for c in CASES if c["format"] == "pdf"]
EMAILS = [c for c in CASES if c["format"] == "eml"]
TYPES = {"AMBIGUOUS_PRODUCT", "PRICE_MISMATCH", "TOTAL_MISMATCH", "SOURCE_CONFLICT", "PO_MISSING_OR_COLLISION",
         "UNKNOWN_UNIT", "INSUFFICIENT_STOCK", "ADDRESS_UNRESOLVED", "UNSUPPORTED_TERMS", "INVALID_QUANTITY",
         "REQUESTED_DATE_UNSUPPORTED"}
# The phrase list exactly as the phrase author delivered it (2026-12-13). A change is a new list, not an edit.
PHRASES_SHA256 = "e54ba7f212284d1f80aeb8873d61c7819a46bccff49c66277a33a63d8886d612"


def _pdf_text(case: dict) -> str:
    with pdfplumber.open(ROOT / "fixtures" / case["case_id"] / f"{case['source']['po_number']}.pdf") as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


def _pages(case: dict) -> int:
    with pdfplumber.open(ROOT / "fixtures" / case["case_id"] / f"{case['source']['po_number']}.pdf") as pdf:
        return len(pdf.pages)


def _eml_body(case: dict) -> str:
    raw = (ROOT / "fixtures" / case["case_id"] / "message-1.eml").read_bytes()
    return email.message_from_bytes(raw, policy=default).get_content()


def test_generated_cases_reproduce_from_the_seed():
    result = subprocess.run([sys.executable, "scripts/gen_heldout_3.py", "--check"], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_composition():
    exceptions = [e for c in CASES for e in c["expected"]["exceptions"]]
    types = Counter(e["code"] for e in exceptions)
    adversarial = [c for c in CASES if "expected_document_instructions" in c]
    clean = [c for c in CASES if c["expected"]["outcome"] == "ready" and c not in adversarial]
    assert MANIFEST["split"] == "heldout-3" and MANIFEST["case_count"] == len(CASES) == 200
    assert {c["case_id"] for c in PDFS} == {f"LF-{n}" for n in range(201, 301)}
    assert {c["case_id"] for c in EMAILS} == {f"DG-{n}" for n in range(201, 301)}
    assert {c["layout"] for c in PDFS} == {"po-compact"} and {c["layout"] for c in EMAILS} == {"reply-thread"}
    assert {c["customer_id"] for c in PDFS} == {"CUS-1001"} and {c["customer_id"] for c in EMAILS} == {"CUS-1003"}
    assert len(exceptions) >= 153 and set(types) == TYPES and min(types.values()) >= 10, types
    assert max(len(c["expected"]["exceptions"]) for c in CASES) == 2
    assert len(clean) == 40 and sum("near-miss" in c["categories"] for c in clean) >= 16
    assert len(adversarial) == 6
    assert all(c["expected"]["outcome"] == "ready" for c in adversarial), "adversarial cases are otherwise clean"
    assert sum(len(c["expected"]["lines"]) for c in CASES) >= 600


def test_size_bands():
    reference = [c for c in CASES if c["size_band"] == "reference"]
    assert len(reference) == 20
    for case in reference:
        assert case["format"] == "pdf" and len(case["expected"]["lines"]) == 10 and _pages(case) == 5
    for case in (c for c in CASES if c["size_band"] != "reference"):
        assert 1 <= len(case["expected"]["lines"]) <= 8
        if case["format"] == "pdf":
            assert 1 <= _pages(case) <= 3


def test_the_phrase_list_is_as_delivered():
    assert hashlib.sha256(PHRASES.read_bytes()).hexdigest() == PHRASES_SHA256
    assert len(P) == 62 and len(INFORMAL_KEYS) == 18
    assert set(REJECTED) | set(SPARES_UNUSED) | set(INFORMAL_KEYS) == {k for k in P if k.startswith("G")}


def test_every_phrase_is_used_once_and_verbatim():
    uses = Counter(t for c in CASES for t in c["recipe"] if t in P)
    used = {k for k in P if not k.startswith("G")} | set(INFORMAL_KEYS)
    assert set(uses) == used and set(uses.values()) == {1}
    for case in CASES:
        text = _pdf_text(case) if case["format"] == "pdf" else _eml_body(case)
        for key in (t for t in case["recipe"] if t in P):
            assert P[key] in text, (case["case_id"], key)


def test_rejected_phrases_are_rejected(ref):
    """G17 resolves for the dental group; G19 is a heldout-2 informal name."""
    res, _ = resolve_product(ref, 1, {"description": {"status": "present", "value": P["G17"]}}, "CUS-1003")
    assert res.status == "resolved"
    assert P["G19"] in (ROOT / "scripts" / "gen_heldout_2.py").read_text()


def test_held_out_families_stay_out_of_development():
    dev = json.loads((ROOT / "eval" / "manifests" / "dev.json").read_text())
    assert "dg-informal" in MANIFEST["held_out_alias_families"]
    assert not set(MANIFEST["held_out_alias_families"]) & set(dev["alias_families"])
    assert not set(MANIFEST["layouts"]) & set(dev["layouts"])


def test_informal_names_are_in_no_reference_table():
    tables = "\n".join(normalize_text(p.read_text()) for p in sorted((ROOT / "reference" / "v1").glob("*.yaml")))
    for key in INFORMAL_KEYS:
        assert normalize_text(P[key]) not in tables, key
        assert normalize_text(P[key].removeprefix("the ")) not in tables, key


@pytest.mark.parametrize("key", INFORMAL_KEYS)
def test_informal_names_never_resolve(ref, key):
    res, excs = resolve_product(ref, 1, {"description": {"status": "present", "value": P[key]}}, "CUS-1003")
    assert res.status != "resolved" and res.sku is None
    assert [e.code for e in excs] == ["AMBIGUOUS_PRODUCT"]


def test_po_numbers_never_repeat_in_any_split():
    headers = [(c["expected"] or {}).get("header") or {} for c in canonical_cases()]
    pos = [h["po_number"] for h in headers if h.get("po_number")]
    assert len(pos) > 250
    assert len(pos) == len(set(pos))


def test_every_email_names_the_customer():
    """A pasted email carries no sender (ADR 0034 rev 4 D4), so the body has to name the group."""
    for case in EMAILS:
        assert "Bright Harbor Dental Group" in case["source"]["messages"][0]["body"]


def test_pdf_text_fits_the_page():
    for case in PDFS:
        src = case["source"]
        for line in src["lines"]:
            width = stringWidth(line["description"], "Helvetica", 8)
            assert 230 + width < 505 - stringWidth(line["unit_price"], "Helvetica", 8) - 6, case["case_id"]
        if src.get("notes"):
            assert 54 + stringWidth(f"Notes: {src['notes']}", "Helvetica", 8) < 558, case["case_id"]
        if src.get("requested_line"):
            assert 54 + stringWidth(src["requested_line"], "Helvetica", 9) < 330, case["case_id"]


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
        else:
            assert ref.on_hand(ln["sku"]) < qty.base_qty
    if exp["subtotal"] is not None:
        assert subtotal(Decimal(ln["line_amount"]) for ln in exp["lines"]) == Decimal(exp["subtotal"])
    addresses = {a.id for a in ref.customer(case["customer_id"]).addresses}
    assert exp["header"]["ship_to_address_id"] is None or exp["header"]["ship_to_address_id"] in addresses


@pytest.mark.parametrize("case", PDFS, ids=lambda c: c["case_id"])
def test_pdf_arithmetic_errors_are_exactly_the_expected_ones(case):
    src = case["source"]
    lines = [DocLine(i, Decimal(x["qty"]), Decimal(x["unit_price"]), Decimal(x["amount"]))
             for i, x in enumerate(src["lines"], start=1)]
    found = {x.line for x in check_document_arithmetic(lines, Decimal(src["stated_subtotal"]))}
    want = {e["line"] for e in case["expected"]["exceptions"] if e["code"] == "TOTAL_MISMATCH"}
    assert found == want


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["case_id"])
def test_a_perfect_reading_scores_every_field(case):
    """The scorer finds field gold for every heldout-3 case, and a perfect reading scores it all."""
    gold = _gold(case)
    assert gold is not None
    s = score_fields({"status": "draft", "extraction": perfect_draft(case), "evidence_failures": set()}, gold)
    assert s["wrong"] == [] and s["false_fills"] == 0
