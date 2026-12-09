from pathlib import Path

import pytest

from harbor.parsing import RejectedInput, parse_artifact, parse_text

FIX = Path(__file__).resolve().parent.parent / "fixtures"


def _parse(rel: str):
    p = FIX / rel
    return parse_artifact(p.read_bytes(), p.name)


def test_pdf_splits_side_by_side_columns_and_keeps_boxes():
    doc = _parse("LF-01/WM-PO-24-0187.pdf")
    texts = [s.text for s in doc.segments]
    assert "Ship To" in texts and "Bill To" in texts
    assert texts.count("200 Wharf Street, Suite 1400") == 2  # ship-to and bill-to stay separate chunks
    seg = next(s for s in doc.segments if s.text == "$54.00")
    assert seg.locator["page"] == 1 and len(seg.locator["bbox"]) == 4
    assert doc.metadata["pages"] == 1


def test_xlsx_cells_are_segments_and_po_keeps_leading_zeros():
    doc = _parse("SD-02/CVUSD-PO-000452.xlsx")
    assert doc.segment("a1.Order!B2").text == "000452"
    assert doc.segment("a1.Order!D2").text == "2027-01-08"
    assert doc.segment("a1.Order!C3").locator == {"sheet": "Order", "cell": "C3"}


def test_xlsx_formula_is_rejected_before_any_model_call():
    with pytest.raises(RejectedInput) as exc:
        _parse("SD-03/CVUSD-PO-000453.xlsx")
    assert exc.value.code == "FORMULA_IN_REQUIRED_COLUMN" and exc.value.locator["cell"] == "G2"


def test_eml_headers_and_body_offsets():
    doc = _parse("DG-05/message-1.eml")
    assert doc.segment("a1.h.subject").text.startswith("Subject: Re: Westside restock")
    body = next(s for s in doc.segments if s.text.startswith(">> 6 boxes"))
    assert body.locator["part"] == "body" and body.locator["end"] - body.locator["start"] == len(body.text)


def test_pasted_text_offsets_point_into_the_original():
    raw = "PO 77\n\n3 boxes gloves\r\n"
    doc = parse_text(raw.encode(), "a2")
    seg = doc.segment("a2.l3")
    assert raw[seg.locator["start"]:seg.locator["end"]] == "3 boxes gloves"
    assert doc.segment("a2.l2") is None  # blank lines are not segments


def test_unsupported_and_damaged_inputs_are_rejected():
    with pytest.raises(RejectedInput, match="UNSUPPORTED_FORMAT"):
        parse_artifact(b"x", "order.docx")
    with pytest.raises(RejectedInput, match="UNREADABLE_FILE"):
        parse_artifact(b"not a pdf", "order.pdf")


def test_input_hash_changes_with_content_and_is_stable():
    a = parse_text(b"PO 1\n", "a1")
    assert a.input_hash == parse_text(b"PO 1\n", "a1").input_hash
    assert a.input_hash != parse_text(b"PO 2\n", "a1").input_hash
