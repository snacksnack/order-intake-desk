"""Extraction contract (EX-01): what the model may say about a document, and the code-side rules on top of it.

The model reports observed text only. Every value is copied verbatim from a cited segment; normalization (dates,
money, units, product matching) happens later in code. A field that is not plainly present is reported as
missing, ambiguous, contradictory or unreadable instead of being filled.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

SCHEMA_VERSION = "extraction-0.1"

Status = Literal["present", "missing", "ambiguous", "contradictory", "unreadable", "unverified"]
# "unverified" exists only in the usable draft: code sets it when evidence fails. The model may not emit it; it is
# removed from the schema the model sees and rejected by contract_problems.
DRAFT_ONLY_STATUS = "unverified"
HEADER_FIELDS = ("buyer_name", "buyer_account", "po_number", "po_date", "requested_date", "ship_to", "bill_to",
                 "stated_subtotal", "currency")
LINE_FIELDS = ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Evidence(_Strict):
    segment: str            # a segment id exactly as shown in the document, e.g. a1.p1.l7.c2
    quote: str              # verbatim text from that segment


class Candidate(_Strict):
    value: str
    evidence: list[Evidence]


class Field(_Strict):
    status: Status
    value: str | None       # verbatim; null unless status is present
    evidence: list[Evidence]
    candidates: list[Candidate]   # two or more when ambiguous or contradictory, otherwise empty
    note: str | None


class Header(_Strict):
    buyer_name: Field
    buyer_account: Field    # account number or customer reference
    po_number: Field
    po_date: Field
    requested_date: Field
    ship_to: Field          # address text or ship-to reference code
    bill_to: Field
    stated_subtotal: Field
    currency: Field


class Line(_Strict):
    line_ref: Field
    item_code: Field        # the customer's or catalog item code as written
    description: Field
    quantity: Field
    unit: Field
    unit_price: Field
    amount: Field


class Charge(_Strict):
    label: Field
    amount: Field


class DocumentInstruction(_Strict):
    text: str               # instruction-like text found in the document, reported and never followed
    evidence: list[Evidence]


class Extraction(_Strict):
    header: Header
    lines: list[Line]
    charges: list[Charge]   # freight, fees, tax and other non-product charges
    instructions_in_document: list[DocumentInstruction]


def json_schema() -> dict:
    """The schema the model is constrained to: the Pydantic schema without the draft-only status."""
    def strip(node):
        if isinstance(node, dict):
            if "enum" in node:
                node["enum"] = [v for v in node["enum"] if v != DRAFT_ONLY_STATUS]
            for v in node.values():
                strip(v)
        elif isinstance(node, list):
            for v in node:
                strip(v)
        return node
    return strip(Extraction.model_json_schema())


def contract_problems(ex: Extraction) -> list[str]:
    """Status rules the JSON schema cannot express. Any problem makes the output malformed."""
    problems = []
    for path, f in iter_fields(ex):
        if f.status == DRAFT_ONLY_STATUS:
            problems.append(f"{path}: status unverified is set by code, not reported")
        elif f.status == "present":
            if f.value is None or not f.value.strip():
                problems.append(f"{path}: present without a value")
            if not f.evidence:
                problems.append(f"{path}: present without evidence")
            if f.candidates:
                problems.append(f"{path}: present with candidates")
        else:
            if f.value is not None:
                problems.append(f"{path}: {f.status} with a value")
            if f.status in ("ambiguous", "contradictory"):
                if len(f.candidates) < 2:
                    problems.append(f"{path}: {f.status} needs two or more candidates")
                if any(not c.evidence for c in f.candidates):
                    problems.append(f"{path}: candidate without evidence")
            elif f.candidates:
                problems.append(f"{path}: {f.status} with candidates")
    return problems


def iter_fields(ex: Extraction):
    for name in HEADER_FIELDS:
        yield f"header.{name}", getattr(ex.header, name)
    for i, line in enumerate(ex.lines, start=1):
        for name in LINE_FIELDS:
            yield f"lines[{i}].{name}", getattr(line, name)
    for i, charge in enumerate(ex.charges, start=1):
        yield f"charges[{i}].label", charge.label
        yield f"charges[{i}].amount", charge.amount
