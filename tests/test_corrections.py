"""Reviewer corrections (RC1-746, ADR 0018): views, batches, dependencies, the arithmetic boundary and bound price
acceptance. Pure: no database, no model. The database paths are in tests/integration/test_corrections.py."""

from datetime import timedelta
from decimal import Decimal

import pytest

from harbor.corrections import (
    CorrectionRefused,
    apply_batch,
    check_acceptance,
    diff,
    order_batch,
    parse_batch,
)
from harbor.draft_views import effective_view, source_view
from harbor.hashing import sha256_json
from harbor.identity import compare, material_terms
from harbor.reference import load_reference
from harbor.resolution import SelectionRefused
from harbor.revisions import build
from harbor.validation import Facts, PriceFact, SnapshotFacts, exception_key, validate
from tests.test_extraction import F
from tests.test_validation import draft, line

ART = "ab" * 32
QUOTE = [{"artifact": ART, "segment": "a1.l4", "quote": "2 carton PAP-1001 54.00 108.00"}]
NOTE = [{"note": "Buyer (J. Marsh) confirmed by phone 12-09 10:40"}]


@pytest.fixture(scope="module")
def ref():
    return load_reference("v1")


def payload_of(ref, d, *, selections=(), corrections=(), acceptances=()):
    return build(ref, d, [], list(selections), list(corrections), list(acceptances)).payload


def correct(ref, payload, raw, *, revision=2, actor="okta:reviewer", report=None):
    items = order_batch(parse_batch(raw))
    prices = {i["line"]: check_acceptance(report, i) for i in items if i["kind"] == "accept_authoritative_price"}
    ch = apply_batch(payload, items, revision=revision, actor=actor, accepted_prices=prices)
    return payload_of(ref, payload["draft"], selections=ch.selections, corrections=ch.corrections,
                      acceptances=ch.acceptances)


def validated(ref, payload, facts: Facts | None = None):
    res = payload["resolution"]
    facts = facts or SnapshotFacts(ref).fetch(res["customer"]["customer_id"],
                                              [ln["sku"] for ln in res["lines"] if ln["sku"]])
    return validate(ref, payload, facts, facts.observed_at + timedelta(seconds=1))


def blocking(report):
    return sorted((e["code"], e["rule"], e["line"]) for e in report.exceptions if e["severity"] == "blocking")


def set_field(field, value, *, basis="instruction", line=None, evidence=None, reason="per customer"):
    c = {"kind": "set_field", "basis": basis, "field": field, "value": value, "reason": reason,
         "evidence": evidence if evidence is not None else (QUOTE if basis == "transcription" else NOTE)}
    if line is not None:
        c["line"] = line
    return c


# --- three layers ----------------------------------------------------------------------------------------------------

def test_extracted_transcribed_and_instructed_values_stay_distinct(ref):
    p0 = payload_of(ref, draft(line("PAP-1001", "17", "carton", "$54.00", "$108.00")))
    p1 = correct(ref, p0, [set_field("quantity", "2", basis="transcription", line=1,
                                     evidence=[{**QUOTE[0], "quote": "2 carton"}])])
    p2 = correct(ref, p1, [set_field("quantity", "3", line=1)], revision=3)
    assert p2["draft"] == p0["draft"]                                 # the extraction is never rewritten
    assert source_view(p2)["lines"][0]["quantity"]["value"] == "2"     # what the document says
    eff = effective_view(p2)["lines"][0]["quantity"]
    assert (eff["value"], eff["source"], eff["revision"], eff["actor"]) == ("3", "instruction", 3, "okta:reviewer")
    assert eff["prior"] == {"value": "2", "status": "present", "source": "transcription@r2"}
    assert p2["resolution"]["lines"][0]["base_qty"] == 30
    assert source_view(p0) == effective_view(p0) and "corrections" not in p0   # no corrections, no new keys


def test_a_correction_that_changes_nothing_is_refused(ref):
    p0 = payload_of(ref, draft(line("PAP-1001", "2", "carton")))
    with pytest.raises(CorrectionRefused) as err:
        correct(ref, p0, [set_field("quantity", "2", line=1)])
    assert err.value.code == "NO_CHANGE"


def test_a_transcribed_x3_is_accepted_and_read_as_3(ref):
    """ADR 0038 Q2: corrections use the resolver's rule, so a transcription of "x3" is kept as written and read as 3."""
    p0 = payload_of(ref, draft(line("PAP-1001", "17", "carton", "$54.00", "$108.00")))
    p1 = correct(ref, p0, [set_field("quantity", "x3", basis="transcription", line=1,
                                     evidence=[{**QUOTE[0], "quote": "x3 carton"}])])
    assert source_view(p1)["lines"][0]["quantity"]["value"] == "x3"
    assert p1["resolution"]["lines"][0]["base_qty"] == 30


# --- shape and evidence ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, code", [
    ([set_field("quantity", "2", basis="transcription", line=1, evidence=NOTE)], "QUOTE_REQUIRED"),
    ([set_field("quantity", "2", line=1, evidence=[])], "EVIDENCE_REQUIRED"),
    ([set_field("quantity", "-2", line=1)], "BAD_VALUE"),
    ([set_field("quantity", "lots", line=1)], "BAD_VALUE"),
    ([set_field("quantity", "3x5", line=1)], "BAD_VALUE"),
    ([set_field("quantity", "x0", line=1)], "BAD_VALUE"),
    ([set_field("requested_date", "12/20/2026")], "BAD_VALUE"),
    ([set_field("stated_subtotal", "about 100")], "BAD_VALUE"),
    ([set_field("ship_to", "Dock 4")], "FIELD_NOT_CORRECTABLE"),           # ship-to is an address selection
    ([set_field("unit_price", "9.60", line=1)], "FIELD_NOT_CORRECTABLE"),  # a price is accepted, not typed
    ([set_field("quantity", "2", line=0)], "BAD_CORRECTION"),
    ([{**set_field("quantity", "2", line=1), "basis": "guess"}], "BAD_CORRECTION"),
    ([set_field("quantity", "2", line=1, evidence=[{"artifact": "x", "segment": "s", "quote": "q"}])],
     "BAD_EVIDENCE"),
    ([set_field("quantity", "2", line=1, evidence=[{"note": "n", "by": "me"}])], "BAD_EVIDENCE"),
    ([{**set_field("quantity", "2", line=1), "reason": " "}], "BAD_CORRECTION"),
    ([], "BAD_CORRECTION"),
])
def test_malformed_corrections_are_refused(raw, code):
    with pytest.raises(CorrectionRefused) as err:
        order_batch(parse_batch(raw))
    assert (err.value.status, err.value.code) == (422, code)


# --- batches ---------------------------------------------------------------------------------------------------------

def test_a_batch_runs_in_dependency_order():
    raw = [{"kind": "accept_authoritative_price", "line": 2, "sku": "S", "price": "1", "price_unit": "box",
            "currency": "USD", "reason": "r", "evidence": NOTE},
           set_field("quantity", "3", line=1),
           set_field("amount", "1.00", basis="transcription", line=1),
           {"kind": "select_product", "line": 1, "sku": "S", "reason": "r", "evidence": NOTE},
           {"kind": "select_address", "address_id": "A", "reason": "r", "evidence": NOTE}]
    kinds = [(i["kind"], i.get("basis")) for i in order_batch(parse_batch(raw))]
    assert kinds == [("select_address", None), ("select_product", None), ("set_field", "transcription"),
                     ("set_field", "instruction"), ("accept_authoritative_price", None)]


@pytest.mark.parametrize("raw", [
    [set_field("quantity", "3", line=1), set_field("quantity", "4", line=1)],
    [set_field("quantity", "3", line=1), set_field("quantity", "4", basis="transcription", line=1)],
    [{"kind": "select_customer", "customer_id": "CUS-1001", "reason": "r", "evidence": NOTE}] * 2,
    [{"kind": "select_product", "line": 1, "sku": "A", "reason": "r", "evidence": NOTE},
     {"kind": "accept_authoritative_price", "line": 1, "sku": "A", "price": "1", "price_unit": "box",
      "currency": "USD", "reason": "r", "evidence": NOTE}],
    [{"kind": "select_customer", "customer_id": "CUS-1001", "reason": "r", "evidence": NOTE},
     {"kind": "accept_authoritative_price", "line": 2, "sku": "A", "price": "1", "price_unit": "box",
      "currency": "USD", "reason": "r", "evidence": NOTE}],
])
def test_conflicting_corrections_in_one_batch_are_refused(raw):
    with pytest.raises(CorrectionRefused) as err:
        order_batch(parse_batch(raw))
    assert err.value.code == "CONFLICTING_CORRECTIONS"


# --- dependencies ----------------------------------------------------------------------------------------------------

def test_a_customer_change_drops_every_customer_dependent_choice(ref):
    d = draft(line("PAP-1001", "2", "carton", "$60.00"), line("PEN-2001", "3", "box"))
    p = payload_of(ref, d)
    report = validated(ref, p).to_json()
    p = correct(ref, p, [{"kind": "accept_authoritative_price", "line": 1, "sku": "PAP-1001", "price": "54.00",
                          "price_unit": "carton", "currency": "USD", "reason": "r", "evidence": NOTE},
                         {"kind": "select_address", "address_id": p["resolution"]["customer"]["ship_to_address_id"],
                          "reason": "r", "evidence": NOTE},
                         set_field("unit", "carton", line=2),
                         set_field("quantity", "5", line=2),
                         set_field("po_number", "WM-PO-9")], report=report)
    assert len(p["acceptances"]) == 1 and len(p["corrections"]) == 3
    p = correct(ref, p, [{"kind": "select_customer", "customer_id": "CUS-1001", "reason": "r", "evidence": NOTE}],
                revision=3)
    assert "acceptances" not in p                                          # price acceptance dropped
    assert [s["kind"] for s in p["selections"]] == ["customer"]            # address dropped
    assert {(c["field"], c.get("line")) for c in p["corrections"]} == {("quantity", 2), ("po_number", None)}


def test_a_product_change_drops_that_lines_unit_and_price_choices_only(ref):
    d = draft(line("PAP-1001", "2", "carton", "$60.00"), line("PAP-1003", "1", "carton", "$68.00"))
    p = payload_of(ref, d)
    report = validated(ref, p).to_json()
    accept = [{"kind": "accept_authoritative_price", "line": n, "sku": sku, "price": price,
               "price_unit": "carton", "currency": "USD", "reason": "r", "evidence": NOTE}
              for n, sku, price in ((1, "PAP-1001", "54.00"),
                                    (2, "PAP-1003", report["order"]["lines"][1]["unit_price"]))]
    p = correct(ref, p, accept + [set_field("unit", "ream", line=1, evidence=NOTE)], report=report)
    p = correct(ref, p, [{"kind": "select_product", "line": 1, "sku": "PAP-1002", "override": True,
                          "reason": "buyer meant the 24 lb", "evidence": NOTE}], revision=3)
    assert [a["line"] for a in p["acceptances"]] == [2]
    assert "corrections" not in p
    assert p["resolution"]["lines"][0]["sku"] == "PAP-1002"


# --- product override ------------------------------------------------------------------------------------------------

def test_a_wrong_automatic_match_can_be_overridden_but_not_with_a_discontinued_item(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton")))
    with pytest.raises(SelectionRefused, match="ALREADY_RESOLVED"):
        correct(ref, p, [{"kind": "select_product", "line": 1, "sku": "PAP-1002", "reason": "r", "evidence": NOTE}])
    p2 = correct(ref, p, [{"kind": "select_product", "line": 1, "sku": "PAP-1002", "override": True,
                           "reason": "r", "evidence": NOTE}])
    ln = p2["resolution"]["lines"][0]
    assert (ln["sku"], ln["status"]) == ("PAP-1002", "selected")
    assert "reviewer_override" in {r["rule"] for r in ln["reasons"]}
    discontinued = next(x.sku for x in ref.products if x.status != "active")
    with pytest.raises(SelectionRefused, match="DISCONTINUED"):
        correct(ref, p, [{"kind": "select_product", "line": 1, "sku": discontinued, "override": True,
                          "reason": "r", "evidence": NOTE}])


def test_an_address_must_be_one_of_the_customers(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton"), ship_to="Loading dock"))
    assert validated(ref, p).approvable is False
    other = next(a.id for c in ref.customers if c.id != "CUS-1001" for a in c.addresses)
    with pytest.raises(SelectionRefused, match="NOT_CUSTOMERS_ADDRESS"):
        correct(ref, p, [{"kind": "select_address", "address_id": other, "reason": "r", "evidence": NOTE}])
    mine = ref.customer("CUS-1001").addresses[0].id
    p2 = correct(ref, p, [{"kind": "select_address", "address_id": mine, "reason": "r", "evidence": NOTE}])
    assert validated(ref, p2).approvable


# --- arithmetic boundary ---------------------------------------------------------------------------------------------

def test_an_arithmetic_error_is_not_cleared_by_an_unrelated_change(ref):
    """2 x $54.00 = $110.00 stays blocking after a quantity change on the same line or another one."""
    d = draft(line("PAP-1001", "2", "carton", "$54.00", "$110.00"), line("PEN-2001", "3", "box", "$9.60", "$28.80"))
    p = payload_of(ref, d)
    assert ("TOTAL_MISMATCH", "line.arithmetic", 1) in blocking(validated(ref, p))
    for n in (1, 2):
        changed = validated(ref, correct(ref, p, [set_field("quantity", "4", line=n)]))
        assert ("TOTAL_MISMATCH", "line.arithmetic", 1) in blocking(changed)


def test_a_transcription_of_the_misread_amount_clears_it(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$110.00")))
    fixed = validated(ref, correct(ref, p, [set_field("amount", "108.00", basis="transcription", line=1,
                                                      evidence=[{**QUOTE[0], "quote": "54.00 108.00"}])]))
    assert fixed.approvable and blocking(fixed) == []


def test_a_confirmed_amount_supersedes_the_error_and_keeps_it_visible(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$110.00")))
    before = validated(ref, p)
    key = next(e["key"] for e in before.exceptions if e["rule"] == "line.arithmetic")
    ok = validated(ref, correct(ref, p, [set_field("amount", "108.00", line=1)]))
    assert ok.approvable
    kept = next(e for e in ok.exceptions if e["key"] == key)
    assert kept["severity"] == "warning" and kept["detail"]["superseded_by"]["revision"] == 2
    assert next(c for c in ok.checks if c.rule == "line.confirmed_amount").outcome == "pass"
    wrong = validated(ref, correct(ref, p, [set_field("amount", "110.00", line=1)]))
    assert ("TOTAL_MISMATCH", "line.confirmed_amount", 1) in blocking(wrong)


def test_a_change_that_makes_a_correct_amount_obsolete_is_a_warning(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$108.00"), subtotal="$108.00"))
    r = validated(ref, correct(ref, p, [set_field("quantity", "3", line=1)]))
    assert r.approvable
    assert {w["rule"] for w in r.warnings} == {"line.stated_amount_obsolete", "order.stated_subtotal_obsolete"}
    assert r.order["lines"][0]["line_amount"] == "162.00"


def test_a_subtotal_error_needs_its_own_correction(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton", "$54.00", "$108.00"), subtotal="$118.00"))
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) in blocking(validated(ref, p))
    unrelated = validated(ref, correct(ref, p, [set_field("quantity", "3", line=1)]))
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) in blocking(unrelated)
    confirmed = validated(ref, correct(ref, p, [set_field("stated_subtotal", "108.00")]))
    assert confirmed.approvable


# --- price acceptance ------------------------------------------------------------------------------------------------

def _mismatch(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton", "$50.00")))
    report = validated(ref, p)
    assert ("PRICE_MISMATCH", "line.price", 1) in blocking(report)
    return p, report.to_json()


def accept(price="54.00", **over):
    return {"kind": "accept_authoritative_price", "line": 1, "sku": "PAP-1001", "price": price,
            "price_unit": "carton", "currency": "USD", "reason": "customer agreed to list price", "evidence": NOTE,
            **over}


def test_an_accepted_price_is_bound_to_the_servers_figures(ref):
    p, report = _mismatch(ref)
    for bad in (accept("50.00"), accept(sku="PAP-1002"), accept(price_unit="ream"), accept(currency="CAD")):
        with pytest.raises(CorrectionRefused) as err:
            correct(ref, p, [bad], report=report)
        assert err.value.code == "ACCEPTANCE_MISMATCH" and err.value.detail["server"]["unit_price"] == "54.00"
    p2 = correct(ref, p, [accept()], report=report)
    assert p2["acceptances"][0] | {"evidence": None} == {
        "line": 1, "customer_id": "CUS-1001", "sku": "PAP-1001", "currency": "USD", "price_unit": "carton",
        "unit_price": "54.00", "reason": "customer agreed to list price", "evidence": None, "revision": 2,
        "actor": "okta:reviewer"}
    ok = validated(ref, p2)
    assert ok.approvable and ok.order["lines"][0]["price_source"] == "accepted_authoritative"
    assert "line.price_accepted" in {w["rule"] for w in ok.warnings}


def test_an_acceptance_stops_passing_when_the_price_moves(ref):
    p, report = _mismatch(ref)
    p2 = correct(ref, p, [accept()], report=report)
    snap = SnapshotFacts(ref).fetch("CUS-1001", ["PAP-1001"])
    moved = Facts(snap.source, snap.observed_at, snap.versions,
                  {"PAP-1001": PriceFact("carton", Decimal("55.00"))}, snap.available)
    r = validated(ref, p2, moved)
    assert ("PRICE_MISMATCH", "line.price", 1) in blocking(r)
    assert "54.00" in next(c for c in r.checks if c.rule == "line.price").message


def test_nothing_to_accept_without_a_flagged_price(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton", "$54.00")))
    with pytest.raises(CorrectionRefused) as err:
        correct(ref, p, [accept()], report=validated(ref, p).to_json())
    assert err.value.code == "NOTHING_TO_ACCEPT"
    with pytest.raises(CorrectionRefused) as err:
        correct(ref, p, [accept()], report=None)
    assert (err.value.status, err.value.code) == (409, "VALIDATION_PENDING")


def test_a_quote_is_read_in_the_unit_the_document_wrote(ref):
    """The customer changes 3 boxes to 3 cartons... of pens: the document's $9.60 is still per box, not a mismatch."""
    pens = ref.product("PEN-2001")
    other_unit = next(pk.unit for pk in pens.packaging if pk.unit != "box" and pk.base_units > 12)
    p = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60")))
    r = validated(ref, correct(ref, p, [set_field("unit", other_unit, line=1)]))
    assert next(c for c in r.checks if c.rule == "line.price").outcome == "pass"


# --- keys and diff ---------------------------------------------------------------------------------------------------

def test_charges_key_by_index_and_other_keys_are_unchanged(ref):
    r = validated(ref, payload_of(ref, draft(line("PAP-1001", "2", "carton"), charges=[("Freight", "$12.00"),
                                                                                       ("Fuel", "$3.00")])))
    charge_keys = [e["key"] for e in r.exceptions if e["rule"] == "charges.amount"]
    assert len(set(charge_keys)) == 2
    legacy = sha256_json({"code": "PRICE_MISMATCH", "rule": "line.price", "line": 1, "field": "unit_price",
                          "sku": "PAP-1001"})[:24]
    assert exception_key("PRICE_MISMATCH", "line.price", 1, "unit_price", "PAP-1001") == legacy


def test_diff_names_the_changed_fields(ref):
    p = payload_of(ref, draft(line("PAP-1001", "2", "carton")))
    p2 = correct(ref, p, [set_field("quantity", "3", line=1), set_field("po_number", "WM-PO-2")])
    paths = {c["path"] for c in diff(p, p2)}
    assert paths == {"header.po_number", "lines.1.quantity", "lines.1.normalized"}
    q = next(c for c in diff(p, p2) if c["path"] == "lines.1.quantity")
    assert (q["line"], q["before"]["value"], q["after"]["value"], q["after"]["source"]) == (1, "2", "3",
                                                                                            "instruction@r2")


# --- review round on PR #21 ------------------------------------------------------------------------------------------

def _accepted(price):
    return {"line": 1, "customer_id": "CUS-1001", "sku": "PAP-1001", "currency": "USD", "price_unit": "carton",
            "unit_price": price, "reason": "r", "evidence": NOTE, "revision": 2, "actor": "okta:r"}


def test_accepted_prices_are_material_terms(ref):
    """[P1] Two revisions that differ only in the accepted price are not the same order."""
    d = draft(line("PAP-1001", "2", "carton", "$50.00"))
    a = material_terms(payload_of(ref, d, acceptances=[_accepted("54.00")]))
    b = material_terms(payload_of(ref, d, acceptances=[_accepted("55.00")]))
    same = material_terms(payload_of(ref, d, acceptances=[_accepted("54.0000")]))
    assert compare(a, b)["provable"] and not compare(a, b)["repeat"] and compare(a, b)["differs"] == ["lines"]
    assert compare(a, same)["repeat"]
    assert not compare(a, material_terms(payload_of(ref, d)))["repeat"]      # accepted versus not accepted


def test_the_quote_unit_is_the_unit_the_document_wrote(ref):
    """[P1] '3 box @ $9.60' and '3 pen @ $9.60' changed to box by instruction order the same, but quote differently."""
    boxes = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60")))
    pens = payload_of(ref, draft(line("PEN-2001", "3", "pen", "$9.60")))
    changed = correct(ref, pens, [set_field("unit", "box", line=1)])
    assert effective_view(changed)["lines"][0]["unit"]["value"] == "box"
    result = compare(material_terms(boxes), material_terms(changed))
    assert result["provable"] and not result["repeat"]


def test_an_address_selection_settles_conflicting_ship_to_evidence(ref):
    """[P2] The conflict blocks until a valid address of the customer is selected with evidence; then it passes, and the
    conflict stays visible as a warning with the selection that settled it."""
    ship = F("contradictory", None, [], [{"value": "200 Wharf Street, Port Calder, MA 01999",
                                          "evidence": [{"segment": "a1.l4", "quote": "200 Wharf Street"}]},
                                         {"value": "Loading Dock 4", "evidence": [{"segment": "a1.l9",
                                                                                    "quote": "Loading Dock 4"}]}])
    d = draft(line("PAP-1001", "2", "carton"))
    d["header"]["ship_to"] = ship
    p = payload_of(ref, d)
    before = validated(ref, p)
    assert ("SOURCE_CONFLICT", "header.ship_to", None) in blocking(before)
    assert "header: contradictory" in material_terms(p)["gaps"]
    mine = ref.customer("CUS-1001").addresses[0].id
    p2 = correct(ref, p, [{"kind": "select_address", "address_id": mine, "reason": "buyer confirmed the suite",
                           "evidence": NOTE}])
    after = validated(ref, p2)
    assert after.approvable and blocking(after) == []
    settled = next(c for c in after.checks if c.rule == "header.ship_to")
    assert settled.outcome == "pass" and settled.detail["selected_by"]["address_id"] == mine
    assert len(settled.detail["values"]) == 2
    assert "header.ship_to_selected" in {w["rule"] for w in after.warnings}
    terms = material_terms(p2)
    assert terms["terms"]["ship_to"] == ("selected", mine) and terms["gaps"] == []
