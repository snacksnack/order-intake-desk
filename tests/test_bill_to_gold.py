"""The PDF field gold for bill_to follows what each layout prints (RC1-790; ADR 0034 revision 5).

Read-only and model-free. For every PDF case in every split, the rendered fixture is read back and checked against
pdf_gold: po-standard prints a Bill To block and the gold expects it; po-compact prints none and the gold expects
an abstention. The rule is keyed by layout, so LF-05 and all of heldout-2 follow it without naming a case.
"""

import json

import pdfplumber
import pytest

from scripts.gen_extraction_gold import MISSING, PRINTS_BILL_TO, pdf_gold
from tests.conftest import ROOT, canonical_cases

PDF_CASES = [c for c in canonical_cases() if c["format"] == "pdf"]


def _text(case: dict) -> str:
    with pdfplumber.open(ROOT / "fixtures" / case["case_id"] / f"{case['source']['po_number']}.pdf") as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


def _bill_to_only(src: dict) -> list[str]:
    """Bill-to lines printed nowhere else in the source: the street and city are the ship-to's too."""
    elsewhere = set(src["ship_to"]) | set(src["vendor"]) | {src["buyer"]["name"]}
    return [line for line in src["bill_to"] if line not in elsewhere]


def test_every_pdf_layout_has_a_rule_and_both_are_exercised():
    layouts = {c["layout"] for c in PDF_CASES}
    assert layouts == set(PRINTS_BILL_TO), layouts
    assert {c["case_id"] for c in PDF_CASES if c["layout"] == "po-standard"} == {"LF-01", "LF-02", "LF-03", "LF-04"}
    compact = [c for c in PDF_CASES if c["layout"] == "po-compact"]
    assert "LF-05" in {c["case_id"] for c in compact}
    assert sum(c["split"] == "heldout-2" for c in compact) == 40


@pytest.mark.parametrize("case", PDF_CASES, ids=lambda c: c["case_id"])
def test_bill_to_gold_matches_the_rendered_pdf(case):
    src, text = case["source"], _text(case)
    gold = pdf_gold(case)["header"]["bill_to"]
    only = _bill_to_only(src)
    assert only, "the source's bill-to needs a line of its own for this check to mean anything"
    if case["layout"] == "po-standard":
        assert "Bill To" in text
        assert all(line in text for line in src["bill_to"]), src["bill_to"]
        assert gold == {"contains_all": src["bill_to"][-2:]}
    else:
        assert "bill" not in text.lower()
        # heldout-2's terms page asks for invoices "to be sent to Accounts Payable": a department named in a
        # sentence, with no address. That is the only place a bill-to line may appear; never as a block.
        terms = src.get("terms") or []
        for row in text.splitlines():
            if any(line in row for line in only):
                assert any(para in row for para in terms), row
        assert gold == MISSING


def test_development_gold_on_disk_keeps_bill_to():
    """po-standard development gold is unchanged; gen_extraction_gold.py --check covers the bytes."""
    for case in PDF_CASES:
        if case["split"] != "dev":
            continue
        on_disk = json.loads((ROOT / "eval" / "extraction" / f"{case['case_id']}.json").read_text())
        assert on_disk["header"]["bill_to"] == {"contains_all": case["source"]["bill_to"][-2:]}
