"""Requested-date rules (RC1-801, RC1-802, ADR 0036; RC1-811, ADR 0043): reading written dates, finding delivery
timing in a document, and the validator's matrix. Synthetic drafts and documents, plus the 12 development fixtures.
The RC1-811 tests also use five phrases published in heldout-3's R3 report (A6, A7, B2, B5, D4), verbatim: those cases
are exposed for the requested-date rule (Gate 0 change log)."""

import copy
from datetime import date
from pathlib import Path

import pytest

from harbor.corrections import CorrectionRefused, apply_batch, order_batch, parse_batch
from harbor.dates import CUE_VERSION, delivery_cues, note_timing, read_requested_date
from harbor.identity import compare, material_terms
from harbor.parsing import ParsedDocument, RejectedInput, Segment, parse_artifact, parse_text
from harbor.reference import load_reference
from harbor.revisions import build
from harbor.validation import SnapshotFacts, validate
from tests.test_validation import blockers, check, draft, line

ROOT = Path(__file__).resolve().parent.parent
DEV = ("DG-01", "DG-02", "DG-03", "DG-04", "LF-01", "LF-02", "LF-03", "LF-04", "SD-01", "SD-02", "SD-03", "SD-04")
CUES = {"version": CUE_VERSION,
        "cues": [{"evidence": [{"segment": "a1.l2", "quote": "Need these by end of next week"}]}]}
NO_CUES = {"version": CUE_VERSION, "cues": []}


@pytest.fixture(scope="module")
def ref():
    return load_reference("v1")


# --- reading a stated date (RC1-802) -------------------------------------------------------------------------------

@pytest.mark.parametrize("text, want", [
    ("2027-01-17", date(2027, 1, 17)),
    ("January 17, 2027", date(2027, 1, 17)),
    ("February 3, 2027", date(2027, 2, 3)),
    ("january 8 2027", date(2027, 1, 8)),
    ("Jan 17, 2027", date(2027, 1, 17)),
    ("Jan. 17, 2027", date(2027, 1, 17)),
    ("Sept 3, 2027", date(2027, 9, 3)),
    ("January 21st, 2027", date(2027, 1, 21)),
    ("17 January 2027", date(2027, 1, 17)),
    ("17th January, 2027", date(2027, 1, 17)),
    ("Friday, January 15, 2027", date(2027, 1, 15)),
    ("Fri. 15 January 2027", date(2027, 1, 15)),
    ("  January   17,  2027 ", date(2027, 1, 17)),
])
def test_unambiguous_dates_read(text, want):
    assert read_requested_date(text).date == want


@pytest.mark.parametrize("text", [
    "01/02/2027", "1.2.27", "2027/01/17",                      # numeric forms other than ISO (Q2)
    "January 17", "17 January",                                # no year (Q3)
    "Jan 17 27", "January 17, 27",                             # two-digit years
    "by January 17, 2027", "no later than January 17, 2027",   # wording around the date (Q4)
    "next Tuesday", "end of next week", "ASAP", "before the holidays",
    "January 15-17, 2027", "January 17, 2027 at 9am",
    "Thursday, January 15, 2027",                              # the weekday disagrees
    "January 21th, 2027", "February 30, 2027", "2027-02-30", "Smarch 3, 2027", "",
])
def test_everything_else_is_refused(text):
    reading = read_requested_date(text)
    assert reading.date is None and reading.refused


# --- finding delivery timing (RC1-801) -----------------------------------------------------------------------------

def quotes(doc) -> list[str]:
    return [e["quote"] for cue in delivery_cues(doc)["cues"] for e in cue["evidence"]]


@pytest.mark.parametrize("text", [
    "Please deliver by end of next week", "Need these by end of next week", "We need them by Friday",
    "Deliver to the Westside office by the 20th", "Requested date: whenever you can", "Ship by Monday",
    "No later than the 15th please", "Due: after the holidays", "ASAP please", "This one is urgent", "Rush order",
    "Delivery before the holidays", "> Please deliver by end of next week",
])
def test_stated_timing_is_a_cue(text):
    assert quotes(parse_text(f"Hi,\n{text}\nThanks\n".encode())) == [text]


@pytest.mark.parametrize("text", [
    "Please deliver to the Harbor Street office", "Delivery address: 12 Main St", "Requested Date",
    "Requested delivery:", "Payment due upon receipt", "Net 30, payment due in 30 days", "Let me know when it arrives",
    "Date: Wed, Dec 2, 2026 at 5:40 PM", "Sent: Friday, December 4, 2026", "From: Dana <dana@example.test>",
    "On Fri, Dec 4, 2026 at 10:02 AM Dana Whitfield wrote:", "> On Fri, Dec 4, 2026 at 10:02 AM Dana wrote:",
])
def test_labels_places_payment_terms_and_message_headers_are_not(text):
    assert quotes(parse_text(f"Hi,\n{text}\nThanks\n".encode())) == []


def test_a_pdf_line_is_read_across_its_columns():
    seg = [Segment("a1.p1.l4.c1", "Requested Delivery:", {}), Segment("a1.p1.l4.c2", "end of next week", {}),
           Segment("a1.p1.l5.c1", "Requested Delivery:", {})]
    doc = ParsedDocument("a1", "pdf", "0" * 64, seg)
    assert delivery_cues(doc)["cues"] == [{"evidence": [{"segment": "a1.p1.l4.c1", "quote": "Requested Delivery:"},
                                                        {"segment": "a1.p1.l4.c2", "quote": "end of next week"}]}]


def test_a_spreadsheet_cell_is_read_with_its_column_header():
    seg = [Segment("a1.Order!D1", "Requested Date", {}), Segment("a1.Order!E1", "Description", {}),
           Segment("a1.Order!D2", "end of next week", {}), Segment("a1.Order!E2", "Copy paper", {})]
    cues = delivery_cues(ParsedDocument("a1", "xlsx", "0" * 64, seg))["cues"]
    assert [[e["segment"] for e in c["evidence"]] for c in cues] == [["a1.Order!D1", "a1.Order!D2"]]


@pytest.mark.parametrize("case", DEV)
def test_development_fixtures_have_cues_only_where_a_date_is_stated(case):
    """No cue where the development gold expects no date (LF-02, SD-04, DG-01..04), so the guard blocks none of
    them; the dated PDFs and sheets do have one."""
    for i, path in enumerate(sorted((ROOT / "fixtures" / case).iterdir()), start=1):
        try:
            doc = parse_artifact(path.read_bytes(), path.name, f"a{i}")
        except RejectedInput:
            assert case == "SD-03"   # the formula case never reaches extraction
            continue
        found = quotes(doc)
        if case in ("LF-01", "LF-03", "LF-04", "SD-01", "SD-02"):
            assert any(q.startswith(("Requested Delivery: 20", "20")) for q in found), found
        else:
            assert found == [], found


# --- the validator's matrix (ADR 0036 section 1) -------------------------------------------------------------------

def run(ref, d, cues=NO_CUES, corrections=()):
    built = build(ref, d, [], [], list(corrections), date_cues=cues)
    facts = SnapshotFacts(ref).fetch(built.resolution.customer.customer_id,
                                     [ln.sku for ln in built.resolution.lines if ln.sku])
    return validate(ref, built.payload, facts, facts.observed_at)


def clean(**kw):
    return draft(line("PAP-1001", "2", "carton"), **kw)


@pytest.mark.parametrize("written", ["January 17, 2027", "February 3, 2027", "January 8, 2027", "17 January 2027"])
def test_rc1_802_exit_written_dates_validate_and_the_order_carries_iso(ref, written):
    r = run(ref, clean(requested=written), cues=CUES)
    assert r.approvable and blockers(r) == []
    c = check(r, "header.requested_date")
    assert c.outcome == "pass" and c.detail["as_written"] == written and c.detail["form"] == "written"
    assert r.order["requested_date"] == read_requested_date(written).date.isoformat()


def test_rc1_801_exit_a_vague_date_read_as_missing_is_not_approvable(ref):
    """The model abstained, the document states timing, and nothing else is wrong: the order is held."""
    r = run(ref, clean(), cues=CUES)
    assert not r.approvable and blockers(r) == [("REQUESTED_DATE_UNSUPPORTED", None)]
    c = check(r, "header.requested_date")
    assert c.outcome == "unknown" and c.evidence == CUES["cues"][0]["evidence"]
    assert r.order["requested_date"] is None


def test_a_written_date_the_model_dropped_still_blocks(ref):
    """802's reader changes only present values, so a model that abstains on a real date cannot reopen 801."""
    cues = {"version": CUE_VERSION, "cues": [{"evidence": [{"segment": "a1.l2",
                                                            "quote": "Please deliver by January 17, 2027"}]}]}
    assert blockers(run(ref, clean(), cues=cues)) == [("REQUESTED_DATE_UNSUPPORTED", None)]


def test_a_vague_date_carried_as_text_blocks_and_never_reaches_the_order(ref):
    r = run(ref, clean(requested="by end of next week"), cues=CUES)
    assert blockers(r) == [("REQUESTED_DATE_UNSUPPORTED", None)] and r.order["requested_date"] is None
    assert check(r, "header.requested_date").outcome == "fail"


def test_no_timing_in_the_document_stays_absent(ref):
    r = run(ref, clean(), cues=NO_CUES)
    assert r.approvable and r.order["requested_date"] is None
    assert check(r, "header.requested_date").detail == {"cue_version": CUE_VERSION, "cues": 0}


def test_a_revision_extracted_before_cues_validates_as_before(ref):
    r = run(ref, clean(), cues=None)
    assert r.approvable and check(r, "header.requested_date").detail == {"cues": "not_computed"}


def test_a_wrong_weekday_blocks(ref):
    r = run(ref, clean(requested="Thursday, January 15, 2027"))
    assert blockers(r) == [("REQUESTED_DATE_UNSUPPORTED", None)]
    assert check(r, "header.requested_date").detail["refused"] == "2027-01-15 is not a Thursday"


def test_a_past_written_date_is_a_warning(ref):
    r = run(ref, clean(requested="December 1, 2026"))
    assert r.approvable and [e["severity"] for e in r.exceptions] == ["warning"]


# --- the reviewer's "no delivery date was requested" (Q7) ----------------------------------------------------------

def none_requested(basis="instruction", evidence=None):
    return {"kind": "set_field", "basis": basis, "field": "requested_date", "value": None,
            "reason": "Customer confirmed there is no specific date",
            "evidence": evidence or [{"note": "Phone call with the buyer"}]}


def apply(ref, d, raw, cues=CUES):
    payload = build(ref, d, [], [], date_cues=cues).payload
    ch = apply_batch(payload, order_batch(parse_batch(raw)), revision=2, actor="dev:local", accepted_prices={})
    return payload, ch


def test_a_reviewer_can_record_that_no_date_was_requested(ref):
    d = clean()
    _, ch = apply(ref, d, [none_requested()])
    r = run(ref, d, cues=CUES, corrections=ch.corrections)
    assert r.approvable and r.order["requested_date"] is None
    c = check(r, "header.requested_date")
    assert c.outcome == "pass" and c.detail == {"decided_by": "dev:local", "revision": 2}


def test_recording_it_twice_is_no_change(ref):
    d = clean()
    _, ch = apply(ref, d, [none_requested()])
    again = build(ref, d, [], [], ch.corrections, date_cues=CUES).payload
    with pytest.raises(CorrectionRefused) as err:
        apply_batch(again, order_batch(parse_batch([none_requested()])), revision=3, actor="dev:local",
                    accepted_prices={})
    assert err.value.code == "NO_CHANGE"


@pytest.mark.parametrize("field, line_no", [("po_number", None), ("quantity", 1)])
def test_only_the_requested_date_takes_a_null_value(field, line_no):
    raw = {**none_requested(), "field": field, **({"line": line_no} if line_no else {})}
    with pytest.raises(CorrectionRefused) as err:
        parse_batch([raw])
    assert err.value.code == "BAD_CORRECTION"


# --- identity (Q6, terms-3) ----------------------------------------------------------------------------------------

def test_a_written_date_and_its_iso_form_are_the_same_terms(ref):
    a = build(ref, clean(requested="January 17, 2027"), [], []).payload
    b = build(ref, clean(requested="2027-01-17"), [], []).payload
    c = build(ref, clean(requested="2027-01-18"), [], []).payload
    assert material_terms(a)["terms"]["requested_date"] == ("present", "2027-01-17")
    assert compare(material_terms(a), material_terms(b))["repeat"]
    assert compare(material_terms(a), material_terms(c))["differs"] == ["requested_date"]
    assert material_terms(copy.deepcopy(a))["terms"]["version"] == "terms-4"


# --- RC1-811 (ADR 0043): ordinal words ------------------------------------------------------------------------------

@pytest.mark.parametrize("text, want", [
    ("June first, 2027", date(2027, 6, 1)),
    ("June first 2027", date(2027, 6, 1)),
    ("the fourteenth of January, 2027", date(2027, 1, 14)),
    ("fourteenth of January 2027", date(2027, 1, 14)),
    ("the 14th of January 2027", date(2027, 1, 14)),
    ("14th of January, 2027", date(2027, 1, 14)),
    ("January twenty-first, 2027", date(2027, 1, 21)),
    ("January twenty first, 2027", date(2027, 1, 21)),
    ("the thirty-first of March, 2027", date(2027, 3, 31)),
    ("March second, 2027", date(2027, 3, 2)),
    ("Thursday, the fourteenth of January, 2027", date(2027, 1, 14)),
    ("Tuesday, June first, 2027", date(2027, 6, 1)),
])
def test_ordinal_words_read_as_dates(text, want):
    assert read_requested_date(text).date == want


@pytest.mark.parametrize("text, refused", [
    ("June one, 2027", "not an unambiguous calendar date"),           # a spelled cardinal
    ("the 14 of January 2027", "not an unambiguous calendar date"),   # "the" and "of" need an ordinal
    ("on the fourteenth of January, 2027", "not an unambiguous calendar date"),
    ("the fourteenth of January", "not an unambiguous calendar date"),
    ("February thirtieth, 2027", "not a calendar date"),
    ("June thirty-first, 2027", "not a calendar date"),
    ("Friday, the fourteenth of January, 2027", "2027-01-14 is not a Friday"),
])
def test_ordinal_forms_still_refused(text, refused):
    reading = read_requested_date(text)
    assert reading.date is None and reading.refused == refused


# --- RC1-811 (ADR 0043): timing without a delivery word (date-cues-2) -----------------------------------------------

@pytest.mark.parametrize("text", [
    # strong: a cue on its own
    "Whenever is easiest for you.", "Sometime in the next two weeks.", "At your earliest convenience.",
    "As soon as you can.", "Within 5 working days if you can.", "Within a few days would help.",
    "By end of the week, please.", "End of next month is fine.", "First week of March.", "Next Tuesday works.",
    "Next month is fine.", "Late January if possible.", "Mid-March is best for us.", "Before Thanksgiving please.",
    "We'd love it after New Year's.", "Need it by Christmas.", "Until Memorial Day we are fine.",
    # calendar words beside request wording
    "Monday would be great.", "Friday is fine.", "Could we get it Wednesday?", "We need it in October.",
    "May 3 works for us.", "Ideally the 4th of March.",
    # arrival phrasings and the label
    "Can it get to us before the weekend?", "Hoping it shows up before we open.", "Target date: end of Q1",
    "Date needed: soon as possible",
    # weak, beside a delivery or arrival word
    "Please deliver it tomorrow.", "Deliver to Harbor Street this week.", "Delivery in the morning please.",
    "Can it arrive today?",
    # an obligation word does not hide delivery timing beside a delivery word
    "Deliver within 10 days, invoice after.",
])
def test_timing_stated_without_a_delivery_term_is_a_cue(text):
    assert quotes(parse_text(f"Hi,\n{text}\nThanks\n".encode())) == [text]


# Written from the rule, not from held-out text: timing that is not about delivery, places, greetings and sign-offs.
NOT_DELIVERY_TIMING = [
    "Happy holidays from all of us!", "Happy Holidays,", "Merry Christmas!", "Have a happy New Year!",
    "Best wishes for the new year.", "Season's greetings!", "Talk soon,", "See you Monday.", "Have a great weekend!",
    "Thanks, and enjoy the rest of your week!", "Thanks for your help this week.",
    "Thanks again for the help last month.", "Thank you for the quick turnaround last time.",
    "We ordered the same thing last week.", "We spoke on Tuesday about pricing.", "Hope you had a nice Thanksgiving.",
    "We'll be closed for the holidays.", "The office is closed for renovation that week.",
    "Westside is closed on Fridays.", "I'm out Thursday and Friday.", "I'll be out of the office until January 4.",
    "Office closed December 24 - January 1.", "The new hire starts in January.",
    "Our office hours are Monday to Friday, 8 to 5.", "Mon-Fri 8am-5pm", "Hours: Monday-Friday 8:00-5:00",
    "Our March invoice is attached.", "May we add one more box?", "This time please use the side door.",
    "Please send the invoice to accounts payable.", "Please call me if anything is out of stock.",
    "Please let me know if you need anything else.", "Please confirm the total.", "Same as our usual order.",
    "Deliver it to the Westside office.", "Deliver everything to 18 Harbor Street.", "Please deliver there.",
    "We get deliveries at the back door.", "Please ship it all to 18 Harbor Street.", "Could you send:",
    # deadlines for something other than delivery (RC1-811 replay: a terms clause; the class, not the clause)
    "Returns accepted within 30 days of receipt.", "Invoices are payable by the end of the month.",
    "Payment within 15 days of invoice, please.", "Claims must be made within 5 business days.",
    "Refunds are issued within two weeks.",
]


@pytest.mark.parametrize("text", NOT_DELIVERY_TIMING)
def test_timing_not_about_delivery_is_not_a_cue(text):
    assert quotes(parse_text(f"Hi,\n{text}\nThanks\n".encode())) == []


# --- RC1-811: the ticket's five phrasings, verbatim (heldout-3 R3 report) -------------------------------------------

A6 = "Any chance this can get here before the holidays?"            # DG-292, read as missing in R3
A7 = "Just whenever your truck is next out our way is fine."        # DG-231, read as missing in R3
D4 = "Westside placed the order but Harbor Street is receiving it, please deliver there."   # DG-206, clean


def email(*body: str) -> bytes:
    return ("Hi Harbor team,\n\nCould you send:\n\n- 2 cartons of copy paper\n\n"
            + "\n".join(body) + "\n\nThanks,\nJules\n").encode()


@pytest.mark.parametrize("phrase", [A6, A7])
def test_rc1_811_exit_vague_timing_read_as_missing_is_not_approvable(ref, phrase):
    cues = delivery_cues(parse_text(email("Please deliver to our Westside office.", phrase)))
    assert [e["quote"] for c in cues["cues"] for e in c["evidence"]] == [phrase]
    r = run(ref, clean(), cues=cues)
    assert not r.approvable and blockers(r) == [("REQUESTED_DATE_UNSUPPORTED", None)]
    assert check(r, "header.requested_date").detail == {"cue_version": "date-cues-2", "cues": 1}


def test_rc1_811_exit_a_delivery_word_with_no_timing_is_not_a_cue(ref):
    cues = delivery_cues(parse_text(email(D4)))
    assert cues["cues"] == []
    assert run(ref, clean(), cues=cues).approvable


@pytest.mark.parametrize("written, iso", [("the fourteenth of January, 2027", "2027-01-14"),   # DG-249 (B2)
                                          ("June first, 2027", "2027-06-01")])                 # DG-274 (B5)
def test_rc1_811_exit_ordinal_dates_validate_and_the_order_carries_iso(ref, written, iso):
    r = run(ref, clean(requested=written), cues=CUES)
    assert r.approvable and blockers(r) == [] and r.order["requested_date"] == iso


# --- RC1-811: the model-note backstop (validate-1.7) ----------------------------------------------------------------

def noted(note):
    return clean(requested_date={**F_MISSING, "note": note})


F_MISSING = {"status": "missing", "value": None, "evidence": [], "candidates": [], "note": None}


@pytest.mark.parametrize("cues", [NO_CUES, None])
def test_a_note_quoting_timing_blocks_a_missing_date(ref, cues):
    """The scan found nothing (or ran before cues existed), but the model quoted timing in its own note."""
    note = "Only 'before the holidays' is stated, which is not a date."
    r = run(ref, noted(note), cues=cues)
    assert not r.approvable and blockers(r) == [("REQUESTED_DATE_UNSUPPORTED", None)]
    c = check(r, "header.requested_date")
    assert c.outcome == "unknown" and c.evidence == []
    assert c.detail == {"cue_version": CUE_VERSION, "model_note": note, "quoted": "before the holidays"}


@pytest.mark.parametrize("note", [
    "No delivery date is specified.", "No requested date in the document.", "The week after Presidents' Day is",
    "We're not told a date.", "'Harbor Street office' is the ship-to.",
])
def test_a_note_without_quoted_timing_does_not_block(ref, note):
    assert note_timing(note) is None
    assert run(ref, noted(note), cues=NO_CUES).approvable


def test_a_reviewer_decision_still_clears_a_note_block(ref):
    d = noted("Only 'before the holidays' is stated, which is not a date.")
    _, ch = apply(ref, d, [none_requested()], cues=NO_CUES)
    assert run(ref, d, cues=NO_CUES, corrections=ch.corrections).approvable


def test_an_ordinal_date_and_its_iso_form_are_the_same_terms(ref):
    a = build(ref, clean(requested="June first, 2027"), [], []).payload
    b = build(ref, clean(requested="2027-06-01"), [], []).payload
    assert material_terms(a)["terms"]["requested_date"] == ("present", "2027-06-01")
    assert compare(material_terms(a), material_terms(b))["repeat"]
