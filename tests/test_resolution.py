"""Customer and product resolution (RC1-743): EX-04..06, AT-06..08. Pure functions, no database, no model."""

import json
from pathlib import Path

import pytest

from harbor.hashing import sha256_file
from harbor.reference import REFERENCE_ROOT, CustomerAlias
from harbor.resolution import SelectionRefused, check_selection, resolve, resolve_customer, singular
from scripts.measure_resolution import measure
from tests.test_extraction import F, ev

ROOT = Path(__file__).resolve().parent.parent
BHD = "Dana Whitfield <dana.whitfield@brightharbordental.example>"


def present(value, seg="a1.l1"):
    return F("present", value, [ev(seg, value)])


def line(code=None, desc=None, qty=None, unit=None):
    fields = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    for name, value in (("item_code", code), ("description", desc), ("quantity", qty), ("unit", unit)):
        if value is not None:
            fields[name] = present(value)
    return fields


def draft(*lines, account=None, name=None, ship_to=None):
    header = {k: F() for k in ("buyer_name", "buyer_account", "po_number", "po_date", "requested_date", "ship_to",
                               "bill_to", "stated_subtotal", "currency")}
    for key, value in (("buyer_account", account), ("buyer_name", name), ("ship_to", ship_to)):
        if value is not None:
            header[key] = present(value)
    return {"header": header, "lines": list(lines), "charges": [], "instructions_in_document": []}


def codes(res):
    return sorted((e.code, e.line) for e in res.exceptions)


# --- customer (EX-04, AT-06) ---------------------------------------------------------------------------------------

def test_account_number_identifies_the_customer(ref):
    res = resolve_customer(ref, draft(account="WM-20417"))
    assert (res.status, res.customer_id, res.reasons[0].rule) == ("resolved", "CUS-1001", "account_number")


def test_configured_alias_identifies_the_customer(ref):
    assert resolve_customer(ref, draft(name="Calder Valley USD")).customer_id == "CUS-1002"


def test_sender_domain_alone_is_not_proof(ref):
    res = resolve(ref, draft(line(desc="medium gloves", qty="4", unit="boxes")), [BHD])
    assert res.customer.status == "unresolved" and res.customer.customer_id is None
    assert [c.id for c in res.customer.candidates] == ["CUS-1003"]   # narrowed, not proven
    assert ("CUSTOMER_UNRESOLVED", None) in codes(res)


def test_sender_domain_plus_that_customers_ship_to_resolves(ref):
    res = resolve_customer(ref, draft(ship_to="Westside office"), [BHD])
    assert (res.customer_id, res.ship_to_address_id) == ("CUS-1003", "ADR-1003-02")
    assert [r.rule for r in res.reasons] == ["sender_domain", "ship_to_address"]


def test_ship_to_without_a_sender_is_not_proof(ref):
    assert resolve_customer(ref, draft(ship_to="Westside office")).status == "unresolved"


def test_conflicting_identifiers_block(ref):
    res = resolve(ref, draft(account="WM-20417", name="Bright Harbor Dental"))
    assert res.customer.status == "unresolved"
    assert {c.id for c in res.customer.candidates} == {"CUS-1001", "CUS-1003"}
    assert ("CUSTOMER_UNRESOLVED", None) in codes(res)


# --- products (EX-05) ----------------------------------------------------------------------------------------------

def test_lookup_order_and_match_reasons(ref):
    res = resolve(ref, draft(line("PAP-1001", "anything", "2", "carton"),
                             line("CV-000207", "Pencils", "10", "dozen"),
                             line(desc="large gloves", qty="2", unit="boxes"),
                             line(desc="yellow legal pad", qty="4", unit="dozen"),
                             line(desc="disinfecting wipes", qty="2", unit="cases"),
                             name="Calder Valley USD"))
    got = [(r.sku, r.reasons[0].rule) for r in res.lines]
    # "large gloves" is Bright Harbor's alias, not Calder Valley's: for the district it resolves only because every
    # word matches exactly one catalog item, and the reason says so
    assert got == [("PAP-1001", "exact_sku"), ("PCL-2101", "customer_item_code"), ("GLV-7103", "catalog_text"),
                   ("NTE-2304", "catalog_alias"), ("BRK-7007", "catalog_text")]


def test_customer_alias_needs_the_customer(ref):
    # Every v1 Bright Harbor alias is also a unique catalog text match, so add one that is not.
    extra = CustomerAlias(customer_id="CUS-1001", alias="office pens", sku="PEN-2001", family="test")
    with_alias = ref.model_copy(update={"customer_aliases": [*ref.customer_aliases, extra]})
    known = resolve(with_alias, draft(line(desc="office pens", qty="1", unit="box"), account="WM-20417"))
    assert (known.lines[0].sku, known.lines[0].reasons[0].rule) == ("PEN-2001", "customer_alias")
    unknown = resolve(with_alias, draft(line(desc="office pens", qty="1", unit="box")))
    assert unknown.lines[0].sku is None and ("AMBIGUOUS_PRODUCT", 1) in codes(unknown)


def test_customer_item_codes_are_strings_and_need_the_customer(ref):
    cv = dict(name="Calder Valley USD")
    assert resolve(ref, draft(line("CV-000112", qty="1", unit="carton"), **cv)).lines[0].sku == "PAP-1001"
    assert resolve(ref, draft(line("CV-112", qty="1", unit="carton"), **cv)).lines[0].sku is None
    blocked = resolve(ref, draft(line("CV-000112", "Copy paper letter white", "1", "carton")))
    assert blocked.lines[0].sku is None   # without the customer, a code plus a unique-looking text does not resolve
    assert blocked.lines[0].reasons[0].rule == "unrecognized_code"


def test_a_unique_text_match_needs_two_words(ref):
    res = resolve(ref, draft(line(desc="wipes", qty="1", unit="canister"), account="WM-20417"))
    assert res.lines[0].sku is None and [c.id for c in res.lines[0].candidates] == ["BRK-7007"]
    assert ("AMBIGUOUS_PRODUCT", 1) in codes(res)


def test_candidate_sets_are_bounded(ref):
    res = resolve(ref, draft(line(desc="paper"), account="WM-20417"))
    assert 1 < len(res.lines[0].candidates) <= 8


# --- discontinued and units (EX-05/06, AT-07) ----------------------------------------------------------------------

def test_discontinued_code_is_shown_never_substituted(ref):
    res = resolve(ref, draft(line("CV-004410", "Construction paper 9x12 (budget)", "15", "pack"),
                             account="CVUSD-0042"))
    ln = res.lines[0]
    assert ln.sku is None and [(c.id, c.status) for c in ln.candidates] == [("SCH-9090", "discontinued"),
                                                                            ("SCH-9001", "active")]
    [exc] = res.exceptions
    assert (exc.code, exc.detail["reason"], exc.detail["replaced_by"]) == ("AMBIGUOUS_PRODUCT", "discontinued",
                                                                           "SCH-9001")


def test_discontinued_items_are_never_text_candidates_for_selection(ref):
    res = resolve(ref, draft(line(desc="blue pens"), account="WM-20417"))
    assert "PEN-2090" not in {c.id for c in res.lines[0].candidates}
    assert any(r.rule == "discontinued_excluded" for r in res.lines[0].reasons)


def test_ambiguous_product_with_a_case_unit_is_not_converted(ref):
    """AT-07, PRD 5.2: "two cases of the usual blue pens"."""
    res = resolve(ref, draft(line(desc="the usual blue pens", qty="two", unit="cases"), name="Bright Harbor Dental"))
    ln = res.lines[0]
    assert ln.sku is None and ln.base_qty is None
    assert [c.id for c in ln.candidates] == ["PEN-2001", "PEN-2004", "PEN-2006", "PEN-2009", "PEN-2011"]
    assert codes(res) == [("AMBIGUOUS_PRODUCT", 1), ("UNKNOWN_UNIT", 1)]


def test_units_follow_the_products_packaging(ref):
    res = resolve(ref, draft(line("PEN-2001", qty="two", unit="cases"), line("PEN-2004", qty="2", unit="case"),
                             account="WM-20417"))
    assert (res.lines[0].order_unit, res.lines[0].base_qty) == ("case", 288)
    assert ("UNKNOWN_UNIT", 2) in codes(res) and res.lines[1].base_qty is None


def test_a_customer_item_supplies_the_unit_only_when_none_is_written(ref):
    res = resolve(ref, draft(line("CV-000207", qty="10"), account="CVUSD-0042"))
    assert (res.lines[0].order_unit, res.lines[0].base_qty) == ("dozen", 120)


def test_bad_quantities_are_exceptions(ref):
    res = resolve(ref, draft(line("PAP-1001", qty="lots", unit="carton"), line("PAP-1001", qty="0", unit="carton"),
                             account="WM-20417"))
    assert codes(res) == [("INVALID_QUANTITY", 1), ("INVALID_QUANTITY", 2)]


def test_a_quantity_may_carry_one_multiplier(ref):
    """ADR 0038 (RC1-806): "x3" is 3 cartons; R2 showed the false blocker once SKU and unit were settled."""
    for written in ("x3", "3x", "×3", "x 3"):
        res = resolve(ref, draft(line("PAP-1001", qty=written, unit="carton"), account="WM-20417"))
        assert codes(res) == [] and res.lines[0].order_qty == "3", written
    res = resolve(ref, draft(line("PAP-1001", qty="3x5", unit="carton"), line("PAP-1001", qty="x0", unit="carton"),
                             account="WM-20417"))
    assert codes(res) == [("INVALID_QUANTITY", 1), ("INVALID_QUANTITY", 2)]


@pytest.mark.parametrize("word,want", [("boxes", "box"), ("gloves", "glove"), ("wipes", "wipe"), ("cases", "case"),
                                       ("glass", "glass"), ("supplies", "supply"), ("pens", "pen")])
def test_singular(word, want):
    assert singular(word) == want


# --- selections (EX-04/06, AT-08) ----------------------------------------------------------------------------------

PENS = draft(line(desc="the usual blue pens", qty="two", unit="cases"), name="Bright Harbor Dental")


def pick(sku, line_no=1):
    return {"kind": "product", "line": line_no, "sku": sku, "reason": "Dana confirmed by phone",
            "evidence": "call 12-09 10:14"}


def test_a_selection_must_be_a_supplied_active_candidate(ref):
    line_res = resolve(ref, PENS).lines[0]
    with pytest.raises(SelectionRefused, match="UNKNOWN_SKU"):
        check_selection(ref, line_res, "PEN-9999")              # invented: AT-08
    with pytest.raises(SelectionRefused, match="NOT_A_CANDIDATE"):
        check_selection(ref, line_res, "PEN-2002")              # real, but black ink and never offered
    disc = resolve(ref, draft(line("CV-004410", qty="1", unit="pack"), account="CVUSD-0042")).lines[0]
    with pytest.raises(SelectionRefused, match="DISCONTINUED"):
        check_selection(ref, disc, "SCH-9090")


def test_a_selection_resolves_the_line_and_its_unit(ref):
    res = resolve(ref, PENS, selections=[pick("PEN-2001")])
    ln = res.lines[0]
    assert (ln.status, ln.sku, ln.order_unit, ln.base_qty) == ("selected", "PEN-2001", "case", 288)
    assert "reviewer_selection" in [r.rule for r in ln.reasons] and res.exceptions == []
    # a product whose packaging has no case keeps the unit blocked: a selection is not a conversion
    other = resolve(ref, PENS, selections=[pick("PEN-2004")])
    assert codes(other) == [("UNKNOWN_UNIT", 1)]


@pytest.mark.parametrize("choice,code", [(pick("PEN-2001", 2), "NO_SUCH_LINE"), (pick("PEN-9999"), "UNKNOWN_SKU")])
def test_bad_selections_are_refused(ref, choice, code):
    with pytest.raises(SelectionRefused, match=code):
        resolve(ref, PENS, selections=[choice])


def test_a_resolved_line_cannot_be_overridden(ref):
    d = draft(line("PAP-1001", qty="1", unit="carton"), account="WM-20417")
    with pytest.raises(SelectionRefused, match="ALREADY_RESOLVED"):
        resolve(ref, d, selections=[pick("PAP-1003")])


def test_a_customer_selection_unlocks_that_customers_codes(ref):
    d = draft(line("CV-000207", qty="10", unit="dozen"))
    assert resolve(ref, d).lines[0].sku is None
    chosen = {"kind": "customer", "customer_id": "CUS-1002", "reason": "PO header names the district",
              "evidence": "a1.p1.l2"}
    res = resolve(ref, d, selections=[chosen])
    assert (res.customer.status, res.lines[0].sku, codes(res)) == ("selected", "PCL-2101", [])
    with pytest.raises(SelectionRefused, match="UNKNOWN_CUSTOMER"):
        resolve(ref, d, selections=[{**chosen, "customer_id": "CUS-9999"}])


def test_a_selection_never_becomes_a_reusable_alias(ref):
    before = {p.name: sha256_file(p) for p in (REFERENCE_ROOT / "v1").iterdir()}
    resolve(ref, PENS, selections=[pick("PEN-2001")])
    assert resolve(ref, PENS).lines[0].sku is None        # the next case with the same words is still ambiguous
    assert {p.name: sha256_file(p) for p in (REFERENCE_ROOT / "v1").iterdir()} == before


# --- the measurement behind "no ranking call yet" ------------------------------------------------------------------

def test_frozen_spike_extractions_resolve_with_no_wrong_sku():
    """RC1-743 decision 2: deterministic matching over the accepted extractor's real output. A change that makes
    any line resolve to a wrong SKU, or loses an expected exception, fails here."""
    out = measure()
    assert out["lines"].get("WRONG", 0) == 0
    assert out["customer"] == {"correct": 36}
    assert out["exceptions"]["found"] == out["exceptions"]["expected"] and out["exceptions"]["extra"] == 0
    assert set(out["lines"]) <= {"correct", "held_ambiguous"}


def test_canonical_answers_cover_the_ambiguous_dev_lines():
    held = [c for c in (json.loads(p.read_text()) for p in sorted((ROOT / "eval" / "canonical").glob("*.json")))
            if c["split"] == "dev" and c["expected"] and any(ln.get("sku") is None for ln in c["expected"]["lines"])]
    assert sorted(c["case_id"] for c in held) == ["DG-02", "SD-04"]
