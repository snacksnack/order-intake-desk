"""Adding and removing lines (RC1-763, ADR 0027): stable IDs, the two bases, evidence rules, dependent choices,
arithmetic boundaries, identity, review-view diffs and the frozen-run measurement. Pure: no database, no model. The
database paths (evidence against stored parses, history, 409, amendments, approval) are in
tests/integration/test_line_edits.py."""

import copy

import pytest

from harbor.corrections import (
    MAX_LINES,
    CorrectionRefused,
    Source,
    apply_batch,
    check_acceptance,
    diff,
    order_batch,
    parse_batch,
    review_view,
    verify_evidence,
)
from harbor.draft_views import effective_view, known_ids, source_view
from harbor.draft_views import lines as draft_lines
from harbor.identity import compare, material_terms
from harbor.link_decisions import DecisionRefused, _check_shape
from harbor.parsing.document import ParsedDocument, Segment
from harbor.reference import load_reference
from harbor.resolution import SelectionRefused
from harbor.revisions import build
from scripts.measure_line_edits import measure
from tests.test_corrections import NOTE, blocking, set_field, validated
from tests.test_extraction import F, ev
from tests.test_validation import draft, line

ART = "cd" * 32
OTHER = "ef" * 32


@pytest.fixture(scope="module")
def ref():
    return load_reference("v1")


def payload_of(ref, d, **kw):
    return build(ref, d, [], list(kw.get("selections", ())), list(kw.get("corrections", ())),
                 list(kw.get("acceptances", ())), list(kw.get("line_edits", ()))).payload


def edit(ref, payload, raw, *, revision=2, report=None, sources=None):
    """One batch applied onto a payload, as revisions.corrected does, without the database. Returns (payload, ids)."""
    items = order_batch(parse_batch(raw, line_edits=True))
    if sources is not None and any("quote" in e for it in items for e in it["evidence"]):
        for it in items:
            verify_evidence(sources, it)
    prices = {i["line"]: check_acceptance(report, i) for i in items if i["kind"] == "accept_authoritative_price"}
    ch = apply_batch(payload, items, revision=revision, actor="okta:reviewer", accepted_prices=prices,
                     sources=sources or {})
    return payload_of(ref, payload["draft"], selections=ch.selections, corrections=ch.corrections,
                      acceptances=ch.acceptances, line_edits=ch.line_edits), [a["line"] for a in ch.added]


def quote(text, seg="a1.l4", artifact=ART):
    return {"artifact": artifact, "segment": seg, "quote": text}


def add(fields, *, basis="transcription", evidence=None, product=None, reason="the document states it"):
    raw = {"kind": "add_line", "basis": basis, "fields": fields, "reason": reason,
           "evidence": evidence if evidence is not None else
           ([quote(" ".join(fields.values()))] if basis == "transcription" else NOTE)}
    if product is not None:
        raw["product"] = product
    return raw


def remove(n, *, basis="instruction", finding=None, evidence=None, reason="the buyer cancelled it"):
    raw = {"kind": "remove_line", "basis": basis, "line": n, "reason": reason,
           "evidence": evidence if evidence is not None else
           ([quote("Subtotal 108.00", "a1.l6")] if basis == "transcription" else NOTE)}
    if finding is not None:
        raw["finding"] = finding
    return raw


PAPER = {"item_code": "PAP-1001", "quantity": "2", "unit": "carton", "unit_price": "$54.00", "amount": "$108.00"}


def refused(fn, code):
    with pytest.raises((CorrectionRefused, SelectionRefused)) as err:
        fn()
    assert err.value.code == code, err.value
    return err.value


def ids(view):
    return [lid for lid, _ in draft_lines(view)]


# --- off by default --------------------------------------------------------------------------------------------------

def test_line_edits_are_refused_unless_enabled():
    for raw in (add(PAPER), remove(1)):
        with pytest.raises(CorrectionRefused) as err:
            parse_batch([raw])
        assert (err.value.code, err.value.status) == ("LINE_EDITS_DISABLED", 422)
    with pytest.raises(DecisionRefused) as err:   # an amendment carries the same switch
        _check_shape(actor="okta:r", decision="apply_amendment", revisions={"this": 1, "logical": 1},
                     reason="the buyer's follow-up", evidence=None,
                     corrections=[add(PAPER, basis="instruction", evidence=NOTE)], client_request_id="req-00000001")
    assert err.value.code == "LINE_EDITS_DISABLED"


# --- adding by transcription: the document states a line extraction dropped -------------------------------------------

def test_a_dropped_line_restored_by_transcription_repairs_the_document_arithmetic(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60", "$28.80"), subtotal="$136.80"))
    before = validated(ref, p)
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) in blocking(before)
    p2, new = edit(ref, p, [add(PAPER, evidence=[quote("PAP-1001 2 carton $54.00 $108.00")])])
    assert new == [2]
    assert p2["draft"] == p["draft"]                                       # the extraction is never rewritten
    assert ids(source_view(p2)) == ids(effective_view(p2)) == [1, 2]       # the document states it, so both views
    qty = source_view(p2)["lines"][1]["quantity"]
    assert (qty["value"], qty["source"], qty["revision"], qty["actor"]) == ("2", "transcription", 2, "okta:reviewer")
    after = validated(ref, p2)
    assert after.approvable and blocking(after) == []
    assert next(c for c in after.checks if c.rule == "order.subtotal_arithmetic").outcome == "pass"
    assert not after.warnings or "order.stated_subtotal_obsolete" not in {w["rule"] for w in after.warnings}
    assert after.order["lines"][1]["price_source"] == "quoted"


def test_each_added_value_keeps_the_quotes_that_contain_it(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"},
                              evidence=[quote("PAP-1001", "a1.l4"), quote("Qty 2", "a1.l5")])])
    added = p2["line_edits"][0]["fields"]
    assert [e["segment"] for e in added["item_code"]["evidence"]] == ["a1.l4"]
    assert [e["segment"] for e in added["quantity"]["evidence"]] == ["a1.l5"]
    assert added["unit_price"]["status"] == "missing" and added["unit_price"]["evidence"] == []


def test_a_transcription_add_must_quote_every_value_from_this_cases_own_original(ref):
    doc = ParsedDocument("x", "text", ART, [Segment("a1.l4", "PAP-1001 2 carton $54.00 $108.00", {})])
    own = {ART: Source(doc, "case-a", 1, "p1", True)}
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    ok, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"},
                              evidence=[quote("PAP-1001 2 carton")])], sources=own)
    assert ok["line_edits"][0]["line"] == 2
    refused(lambda: edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "3"},
                                      evidence=[quote("PAP-1001 2 carton")])], sources=own), "EVIDENCE_NOT_VERIFIED")
    refused(lambda: edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"},
                                      evidence=[quote("PAP-1001 2 carton", "a1.l9")])], sources=own),
            "EVIDENCE_NOT_VERIFIED")
    inherited = {OTHER: Source(doc, "case-b", 1, "p1", False)}
    refused(lambda: edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"},
                                      evidence=[quote("PAP-1001 2 carton", artifact=OTHER)])], sources=inherited),
            "TRANSCRIPTION_NEEDS_OWN_SOURCE")
    refused(lambda: edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, evidence=NOTE)]), "QUOTE_REQUIRED")
    refused(lambda: edit(ref, p, [add({"quantity": "2"}, evidence=[quote("2")])]), "BAD_CORRECTION")


@pytest.mark.parametrize("raw, code", [
    ({"kind": "add_line", "basis": "transcription", "fields": {"item_code": "X"}, "reason": "r",
      "evidence": [quote("X")]}, "BAD_CORRECTION"),                                        # no quantity
    ({"kind": "add_line", "basis": "transcription", "fields": {"item_code": "X", "quantity": "0"}, "reason": "r",
      "evidence": [quote("X 0")]}, "BAD_VALUE"),
    ({"kind": "add_line", "basis": "transcription", "fields": {"item_code": "X", "quantity": "1", "sku": "Y"},
      "reason": "r", "evidence": [quote("X 1")]}, "BAD_CORRECTION"),                       # unknown field
    ({"kind": "add_line", "basis": "transcription", "fields": {"item_code": "X", "quantity": "1",
                                                               "unit_price": "cheap"}, "reason": "r",
      "evidence": [quote("X 1 cheap")]}, "BAD_VALUE"),
    ({"kind": "add_line", "basis": "neither", "fields": {"item_code": "X", "quantity": "1"}, "reason": "r",
      "evidence": NOTE}, "BAD_CORRECTION"),
    ({"kind": "add_line", "basis": "instruction", "fields": {"item_code": "X", "quantity": "1"}, "reason": "r",
      "evidence": NOTE, "product": {"sku": "PAP-1001", "override": "yes"}}, "BAD_CORRECTION"),
    ({"kind": "remove_line", "basis": "transcription", "line": 1, "reason": "r",
      "evidence": [quote("Subtotal")]}, "REMOVAL_FINDING_REQUIRED"),
    ({"kind": "remove_line", "basis": "transcription", "line": 1, "reason": "r", "finding": {"kind": "guess"},
      "evidence": [quote("Subtotal")]}, "REMOVAL_FINDING_REQUIRED"),
    ({"kind": "remove_line", "basis": "transcription", "line": 1, "reason": "r", "finding": {"kind": "duplicate"},
      "evidence": [quote("Subtotal")]}, "BAD_CORRECTION"),                                 # duplicate of what?
    ({"kind": "remove_line", "basis": "transcription", "line": 1, "reason": "r",
      "finding": {"kind": "not_in_document", "duplicate_of": 2}, "evidence": [quote("x")]}, "BAD_CORRECTION"),
    ({"kind": "remove_line", "basis": "transcription", "line": 1, "reason": "r",
      "finding": {"kind": "not_in_document"}, "evidence": NOTE}, "QUOTE_REQUIRED"),
    ({"kind": "remove_line", "basis": "instruction", "line": 1, "reason": "r",
      "finding": {"kind": "not_in_document"}, "evidence": NOTE}, "BAD_CORRECTION"),        # finding: transcription only
    ({"kind": "remove_line", "basis": "instruction", "line": 0, "reason": "r", "evidence": NOTE}, "BAD_CORRECTION"),
    ({"kind": "remove_line", "basis": "instruction", "line": 1, "reason": "r", "evidence": []}, "EVIDENCE_REQUIRED"),
])
def test_malformed_line_edits_are_refused(raw, code):
    with pytest.raises(CorrectionRefused) as err:
        order_batch(parse_batch([raw], line_edits=True))
    assert err.value.code == code


# --- adding by instruction: the customer asked for a line the document does not state --------------------------------

def test_an_instruction_add_changes_the_order_not_the_document(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60", "$28.80"), subtotal="$28.80"))
    p2, new = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2", "unit": "carton"}, basis="instruction")])
    assert new == [2] and ids(source_view(p2)) == [1] and ids(effective_view(p2)) == [1, 2]
    r = validated(ref, p2)
    assert r.approvable
    assert next(c for c in r.checks if c.rule == "order.subtotal_arithmetic").outcome == "pass"   # still the document
    added = next(ol for ol in r.order["lines"] if ol["line"] == 2)
    assert (added["price_source"], added["unit_price"], added["line_amount"]) == ("derived", "54.00", "108.00")
    assert r.order["subtotal"] == "136.80"
    assert {"order.stated_subtotal_obsolete", "line.price_derived"} <= {w["rule"] for w in r.warnings}


def test_an_instruction_add_refuses_a_quote_or_amount_rather_than_ignoring_it(ref):
    for name in ("unit_price", "amount"):
        err = refused(lambda n=name: order_batch(parse_batch(
            [add({"item_code": "PAP-1001", "quantity": "2", n: "54.00"}, basis="instruction")], line_edits=True)),
            "FIELD_NOT_SUPPORTED")
        assert err.detail == {"fields": [name]}


def test_a_confirmed_amount_on_an_added_line_is_checked_against_the_order(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2", "unit": "carton"}, basis="instruction")])
    ok = validated(ref, edit(ref, p2, [set_field("amount", "108.00", line=2)], revision=3)[0])
    assert next(c for c in ok.checks if c.rule == "line.confirmed_amount").outcome == "pass"
    wrong = validated(ref, edit(ref, p2, [set_field("amount", "100.00", line=2)], revision=3)[0])
    assert ("TOTAL_MISMATCH", "line.confirmed_amount", 2) in blocking(wrong)


def test_an_added_line_has_nothing_to_accept_so_its_price_stays_server_bound(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2", "unit": "carton"}, basis="instruction")])
    report = validated(ref, p2).to_json()
    refused(lambda: edit(ref, p2, [{"kind": "accept_authoritative_price", "line": 2, "sku": "PAP-1001",
                                    "price": "54.00", "price_unit": "carton", "currency": "USD", "reason": "r",
                                    "evidence": NOTE}], revision=3, report=report), "NOTHING_TO_ACCEPT")


def test_an_omitted_line_confirmed_by_the_customer_clears_through_the_effective_order(ref):
    """The document's subtotal includes a line its listing omits. Adding the line by instruction changes the order,
    not the document: the subtotal still fails until the customer's total is confirmed, and then the original failure
    stays visible as a warning. Confirming the subtotal never clears an unrelated line-arithmetic failure."""
    d = draft(line("PEN-2001", "3", "box", "$9.60", "$28.80"), line("PEN-2001", "1", "box", "$9.60", "$10.00"),
              subtotal="$146.80")
    p = payload_of(ref, d)
    assert {("TOTAL_MISMATCH", "order.subtotal_arithmetic", None), ("TOTAL_MISMATCH", "line.arithmetic", 2)} <= \
        set(blocking(validated(ref, p)))
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2", "unit": "carton"}, basis="instruction")])
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) in blocking(validated(ref, p2))
    p3, _ = edit(ref, p2, [set_field("stated_subtotal", "146.40")], revision=3)
    r = validated(ref, p3)
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) not in blocking(r)
    kept = next(e for e in r.exceptions if e["rule"] == "order.subtotal_arithmetic")
    assert kept["severity"] == "warning" and kept["detail"]["superseded_by"]["revision"] == 3
    assert next(c for c in r.checks if c.rule == "order.confirmed_subtotal").outcome == "pass"   # 28.80+9.60+108
    assert ("TOTAL_MISMATCH", "line.arithmetic", 2) in blocking(r)          # unrelated: still blocking


# --- the product choice on an added line -----------------------------------------------------------------------------

def test_the_product_choice_follows_the_select_product_rules(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    refused(lambda: edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, basis="instruction",
                                      product={"sku": "PAP-1002"})]), "ALREADY_RESOLVED")
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, basis="instruction",
                              product={"sku": "PAP-1002", "override": True})])
    assert p2["resolution"]["lines"][1]["sku"] == "PAP-1002"
    discontinued = next(x.sku for x in ref.products if x.status != "active")
    refused(lambda: edit(ref, p, [add({"quantity": "2"}, basis="instruction",
                                      product={"sku": discontinued, "override": True})]), "DISCONTINUED")
    refused(lambda: edit(ref, p, [add({"quantity": "2"}, basis="instruction", product={"sku": "PAP-1001"})]),
            "NOT_A_CANDIDATE")


def test_a_product_only_line_becomes_unresolved_when_the_customer_changes(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    p2, _ = edit(ref, p, [add({"quantity": "2", "unit": "carton"}, basis="instruction",
                              product={"sku": "PAP-1001", "override": True})])
    assert p2["line_edits"][0]["fields"]["item_code"]["status"] == "missing"   # the add records no product
    sel = [s for s in p2["selections"] if s["kind"] == "product"]
    assert [(s["line"], s["sku"], s["revision"]) for s in sel] == [(2, "PAP-1001", 2)]
    assert p2["resolution"]["lines"][1]["sku"] == "PAP-1001"
    p3, _ = edit(ref, p2, [{"kind": "select_customer", "customer_id": "CUS-1001", "reason": "r", "evidence": NOTE}],
                 revision=3)
    assert p3["line_edits"] == p2["line_edits"]                              # the add itself is history, kept
    assert not [s for s in p3["selections"] if s["kind"] == "product"]
    ln = p3["resolution"]["lines"][1]
    assert (ln["sku"], ln["status"]) == (None, "unresolved")
    assert ("AMBIGUOUS_PRODUCT", "line.product", 2) in blocking(validated(ref, p3))


# --- stable IDs ------------------------------------------------------------------------------------------------------

def test_an_added_line_takes_a_new_id_and_a_removed_id_is_never_used_again(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box"), line("PAP-1001", "1", "carton")))
    p2, new = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, basis="instruction"),
                            add({"item_code": "PEN-2001", "quantity": "1"}, basis="instruction")])
    assert new == [3, 4]
    p3, _ = edit(ref, p2, [remove(4), remove(2)], revision=3)
    assert ids(effective_view(p3)) == [1, 3]
    p4, new = edit(ref, p3, [add({"item_code": "PEN-2001", "quantity": "1"}, basis="instruction")], revision=4)
    assert new == [5] and known_ids(p4) == {1, 2, 3, 4, 5}
    p5, _ = edit(ref, p4, [{"kind": "select_customer", "customer_id": "CUS-1001", "reason": "r", "evidence": NOTE}],
                 revision=5)
    assert edit(ref, p5, [add({"item_code": "PEN-2001", "quantity": "1"}, basis="instruction")], revision=6)[1] == [6]


def test_a_payload_without_line_edits_is_unchanged(ref):
    d = draft(line("PEN-2001", "3", "box", "$9.60"))
    p = payload_of(ref, d)
    assert "line_edits" not in p
    assert build(ref, d, [], []).sha256 == build(ref, d, [], [], [], [], []).sha256
    assert not any(path.endswith(".status") for path in review_view(p))


# --- removing by instruction: the customer does not order it ---------------------------------------------------------

def test_an_instruction_removal_leaves_the_document_arithmetic_whole(ref):
    d = draft(line("PEN-2001", "3", "box", "$9.60", "$28.80"), line("PAP-1001", "2", "carton", "$54.00", "$110.00"),
              subtotal="$138.80")
    p = payload_of(ref, d)
    report = validated(ref, p)
    key = next(e["key"] for e in report.exceptions if e["rule"] == "line.arithmetic")
    p2, _ = edit(ref, p, [remove(2)])
    assert ids(source_view(p2)) == [1, 2] and ids(effective_view(p2)) == [1]
    r = validated(ref, p2)
    assert r.approvable, blocking(r)
    assert [ol["line"] for ol in r.order["lines"]] == [1] and r.order["subtotal"] == "28.80"
    kept = next(e for e in r.exceptions if e["key"] == key)        # the document's own error, kept and attributed
    assert kept["severity"] == "warning"
    assert kept["detail"]["superseded_by"] == {"op": "remove", "basis": "instruction", "revision": 2,
                                               "actor": "okta:reviewer", "reason": "the buyer cancelled it"}
    assert next(c for c in r.checks if c.rule == "order.subtotal_arithmetic").outcome == "pass"
    assert "order.stated_subtotal_obsolete" in {w["rule"] for w in r.warnings}


def _with_choices(ref):
    d = draft(line("PEN-2001", "3", "box", "$9.60"), line("PAP-1001", "2", "carton", "$50.00", "$100.00"))
    p = payload_of(ref, d)
    report = validated(ref, p).to_json()
    p, _ = edit(ref, p, [{"kind": "accept_authoritative_price", "line": 2, "sku": "PAP-1001", "price": "54.00",
                          "price_unit": "carton", "currency": "USD", "reason": "r", "evidence": NOTE},
                         set_field("quantity", "3", line=2),
                         set_field("amount", "100.00", basis="transcription", line=2,
                                   evidence=[quote("$100.00")])], report=report)
    p, _ = edit(ref, p, [{"kind": "select_product", "line": 1, "sku": "PEN-2002", "override": True, "reason": "r",
                          "evidence": NOTE}, set_field("quantity", "4", line=1)], revision=3)
    return p


def test_an_instruction_removal_keeps_the_lines_transcriptions_and_drops_the_rest(ref):
    p = _with_choices(ref)
    assert len(p["acceptances"]) == 1 and len(p["corrections"]) == 3
    p2, _ = edit(ref, p, [remove(2)], revision=4)
    assert "acceptances" not in p2
    assert {(c["basis"], c["field"], c["line"]) for c in p2["corrections"]} == {
        ("transcription", "amount", 2), ("instruction", "quantity", 1)}
    assert [(s["line"], s["sku"]) for s in p2["selections"]] == [(1, "PEN-2002")]   # line 1's choice is untouched


def test_a_transcription_removal_drops_every_choice_on_the_line(ref):
    p = _with_choices(ref)
    p2, _ = edit(ref, p, [remove(2, basis="transcription", finding={"kind": "not_an_item"})], revision=4)
    assert "acceptances" not in p2
    assert {(c["field"], c["line"]) for c in p2["corrections"]} == {("quantity", 1)}
    assert ids(source_view(p2)) == ids(effective_view(p2)) == [1]


# --- removing by transcription: the document does not state the line --------------------------------------------------

def _doc(*segments):
    return ParsedDocument("x", "text", ART, [Segment(s, t, {}) for s, t in segments])


def _line_at(seg, text, code="PEN-2001", qty="3"):
    out = line(code, qty, "box")
    for name in ("item_code", "quantity", "unit"):
        out[name] = F("present", out[name]["value"], [ev(seg, text)])
    return out


def test_shared_segments_are_a_diagnostic_never_proof_of_a_duplicate(ref):
    """Two real lines read from one row ('3 box PEN-2001 and 3 box PEN-2002'): the server reports the shared segment
    but removes nothing on its own, and a removal still needs the reviewer's finding."""
    row = "3 box PEN-2001 and 3 box PEN-2002"
    p = payload_of(ref, draft(_line_at("a1.l4", row), _line_at("a1.l4", row, "PEN-2002")))
    own = {ART: Source(_doc(("a1.l4", row)), "case-a", 1, "p1", True)}
    assert validated(ref, p).approvable                                     # both lines are real and kept
    refused(lambda: edit(ref, p, [{"kind": "remove_line", "basis": "transcription", "line": 2, "reason": "r",
                                   "evidence": [quote(row)]}], sources=own), "REMOVAL_FINDING_REQUIRED")
    p2, _ = edit(ref, p, [remove(2, basis="transcription", finding={"kind": "duplicate", "duplicate_of": 1},
                                 evidence=[quote(row)])], sources=own)
    diag = p2["line_edits"][0]["diagnostics"]
    assert diag["shares_segments_with"] == [1] and diag["line_evidence"] == "verified"
    assert p2["line_edits"][0]["finding"] == {"kind": "duplicate", "duplicate_of": 1}
    assert {e["parse"]["parser_version"] for e in diag["examined"]} == {"p1"}


def test_evidence_that_fails_to_verify_is_a_diagnostic_never_proof_of_invention(ref):
    """A real line whose extraction citation is wrong: the diagnostic says unverified, the line is still the
    customer's, and nothing removes it without the reviewer's finding and a quote of what the document says."""
    p = payload_of(ref, draft(_line_at("a1.l9", "3 box PEN-2001")))
    own = {ART: Source(_doc(("a1.l4", "3 box PEN-2001"), ("a1.l9", "Thank you")), "case-a", 1, "p1", True)}
    p = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "1"}, basis="instruction")], sources=own)[0]
    refused(lambda: edit(ref, p, [{"kind": "remove_line", "basis": "transcription", "line": 1, "reason": "r",
                                   "evidence": [quote("Thank you", "a1.l9")]}], revision=3, sources=own),
            "REMOVAL_FINDING_REQUIRED")
    refused(lambda: edit(ref, p, [remove(1, basis="transcription", finding={"kind": "not_in_document"},
                                         evidence=[quote("3 box PEN-2001", "a1.l9")])], revision=3, sources=own),
            "EVIDENCE_NOT_VERIFIED")                                          # the quote must be what is there
    p2, _ = edit(ref, p, [remove(1, basis="transcription", finding={"kind": "not_in_document"},
                                 evidence=[quote("Thank you", "a1.l9")])], revision=3, sources=own)
    removal = p2["line_edits"][-1]
    assert removal["diagnostics"]["line_evidence"] == "unverified"
    assert all(not e["verified"] and e["parse"] == {"case_id": "case-a", "position": 1, "parser_version": "p1"}
               for e in removal["diagnostics"]["examined"])
    assert removal["evidence"][0]["quote"] == "Thank you"


def test_a_duplicate_must_name_another_line_the_document_states(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box"), line("PEN-2001", "3", "box")))
    for dup in (2, 9):
        refused(lambda d=dup: edit(ref, p, [remove(2, basis="transcription",
                                                   finding={"kind": "duplicate", "duplicate_of": d})]),
                "BAD_CORRECTION")


def test_a_duplicated_row_removed_by_transcription_restores_the_arithmetic(ref):
    d = draft(line("PAP-1001", "2", "carton", "$54.00", "$108.00"),
              line("PAP-1001", "2", "carton", "$54.00", "$108.00"), subtotal="$108.00")
    p = payload_of(ref, d)
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) in blocking(validated(ref, p))
    p2, _ = edit(ref, p, [remove(2, basis="transcription", finding={"kind": "duplicate", "duplicate_of": 1})])
    r = validated(ref, p2)
    assert r.approvable and blocking(r) == [] and r.order["subtotal"] == "108.00"
    assert not {w["rule"] for w in r.warnings} & {"order.stated_subtotal_obsolete"}   # a repair, not a change


# --- refusals against the current lines ------------------------------------------------------------------------------

def test_edits_on_a_removed_line_are_refused_naming_the_removal(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60"), line("PAP-1001", "2", "carton")))
    p2, _ = edit(ref, p, [remove(2)])
    for raw in (set_field("quantity", "1", line=2),
                {"kind": "select_product", "line": 2, "sku": "PAP-1002", "override": True, "reason": "r",
                 "evidence": NOTE},
                remove(2)):
        err = refused(lambda r=raw: edit(ref, p2, [r], revision=3), "LINE_REMOVED")
        assert err.detail["removed"] == {"revision": 2, "basis": "instruction", "actor": "okta:reviewer"}
    # the document still states it, so a transcription of what it says remains possible
    p3, _ = edit(ref, p2, [set_field("quantity", "3", basis="transcription", line=2, evidence=[quote("3 carton")])],
                 revision=3)
    assert source_view(p3)["lines"][1]["quantity"]["source"] == "transcription"
    # and finding later that the document never stated it removes it from the source view too
    p4, _ = edit(ref, p3, [remove(2, basis="transcription", finding={"kind": "not_in_document"})], revision=4)
    assert ids(source_view(p4)) == [1]
    refused(lambda: edit(ref, p4, [remove(2, basis="transcription", finding={"kind": "not_in_document"})],
                         revision=5), "LINE_REMOVED")
    refused(lambda: edit(ref, p4, [remove(7)], revision=5), "NO_SUCH_LINE")


def test_an_instruction_added_line_cannot_be_removed_as_absent_from_the_document(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, basis="instruction")])
    refused(lambda: edit(ref, p2, [remove(2, basis="transcription", finding={"kind": "not_in_document"})],
                         revision=3), "BASIS_MISMATCH")
    assert ids(effective_view(edit(ref, p2, [remove(2)], revision=3)[0])) == [1]


def test_the_last_line_cannot_be_removed(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box")))
    refused(lambda: edit(ref, p, [remove(1)]), "LAST_LINE")
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, basis="instruction")])
    assert ids(effective_view(edit(ref, p2, [remove(1)], revision=3)[0])) == [2]


def test_an_order_has_at_most_max_lines(ref):
    p = payload_of(ref, draft(*[line("PEN-2001", "1", "box") for _ in range(MAX_LINES)]))
    refused(lambda: edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "2"}, basis="instruction")]),
            "TOO_MANY_LINES")


def test_a_removal_cannot_share_a_batch_with_another_change_of_that_line(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box"), line("PAP-1001", "2", "carton")))
    refused(lambda: edit(ref, p, [remove(2), set_field("quantity", "1", line=2)]), "CONFLICTING_CORRECTIONS")
    refused(lambda: edit(ref, p, [remove(2), remove(2, basis="transcription", finding={"kind": "not_an_item"})]),
            "CONFLICTING_CORRECTIONS")


# --- identity ---------------------------------------------------------------------------------------------------------

def test_an_added_line_changes_the_order_identity_compares(ref):
    two = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60"), line("PAP-1001", "2", "carton", "$54.00")))
    one = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60")))
    restored, _ = edit(ref, one, [add({"item_code": "PAP-1001", "quantity": "2", "unit": "carton",
                                       "unit_price": "$54.00"}, evidence=[quote("PAP-1001 2 carton $54.00")])])
    assert not compare(material_terms(one), material_terms(two))["repeat"]
    assert compare(material_terms(restored), material_terms(two))["repeat"]
    asked, _ = edit(ref, one, [add({"item_code": "PAP-1001", "quantity": "2", "unit": "carton"}, basis="instruction")])
    result = compare(material_terms(asked), material_terms(two))
    assert result["provable"] and result["differs"] == ["lines"]      # no quote is not the same as a $54.00 quote


def test_a_removed_line_no_longer_counts_for_identity(ref):
    two = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60"), line("PAP-1001", "2", "carton", "$54.00")))
    one = payload_of(ref, draft(line("PEN-2001", "3", "box", "$9.60")))
    assert not compare(material_terms(two), material_terms(one))["repeat"]
    for basis, finding in (("instruction", None), ("transcription", {"kind": "not_in_document"})):
        cut, _ = edit(ref, two, [remove(2, basis=basis, finding=finding)])
        assert compare(material_terms(cut), material_terms(one))["repeat"], basis


def test_terms_of_an_unedited_payload_are_unchanged(ref):
    d = draft(line("PEN-2001", "3", "box", "$9.60"))
    plain = material_terms(payload_of(ref, d))
    assert plain["terms_sha256"] == material_terms(build(ref, copy.deepcopy(d), [], []).payload)["terms_sha256"]
    assert plain["terms"]["version"] == "terms-3"


# --- review view and diff ---------------------------------------------------------------------------------------------

def test_a_diff_shows_an_added_or_removed_line_as_one_entry(ref):
    p = payload_of(ref, draft(line("PEN-2001", "3", "box"), line("PAP-1001", "2", "carton")))
    p2, _ = edit(ref, p, [add({"item_code": "PAP-1001", "quantity": "1"}, basis="instruction")])
    [added] = diff(p, p2)
    assert (added["path"], added["field"], added["line"], added["before"]) == ("lines.3", "line", 3, None)
    assert added["after"]["status"] == {"state": "added", "basis": "instruction", "revision": 2}
    assert added["after"]["quantity"]["source"] == "instruction@r2"
    p3, _ = edit(ref, p2, [remove(2, basis="transcription", finding={"kind": "not_an_item"}),
                           set_field("quantity", "5", line=1)], revision=3)
    changes = {c["path"]: c for c in diff(p2, p3)}
    assert set(changes) == {"lines.1.quantity", "lines.1.normalized", "lines.2"}
    gone = changes["lines.2"]
    assert gone["before"]["product"]["sku"] == "PAP-1001"
    assert gone["after"] == {"status": {"state": "removed", "basis": "transcription", "revision": 3}}
    assert {c["path"] for c in diff(p, p3)} == {"lines.1.quantity", "lines.1.normalized", "lines.2", "lines.3"}


# --- the measurement (no model spend) ---------------------------------------------------------------------------------

def test_frozen_runs_with_a_dropped_or_duplicated_line_are_repaired_by_a_line_edit():
    """Each of the 99 lines in the 36 frozen dev extractions, dropped and then duplicated, repaired with a
    transcription line edit. Business values and outcomes must equal the undamaged run; IDs are checked apart.
    Validation alone notices a dropped line only where the document states a subtotal (36 of 99): the other 63
    are invisible without a reviewer reading the original. A duplicate is noticed 48 times of 99."""
    out = measure()
    assert (out["runs"], out["lines"]) == (36, 99)
    assert out["dropped"] == {"noticed_with_subtotal": 36, "unnoticed_without_subtotal": 63, "restored": 99}
    assert out["duplicated"] == {"noticed": 48, "unnoticed": 51, "flagged_shared": 99, "restored": 99}
    assert out["ids"] == {"fresh": 99}
    assert out["misses"] == []
