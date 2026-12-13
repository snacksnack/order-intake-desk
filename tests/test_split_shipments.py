"""Split-shipment requests (RC1-803, RC1-810; ADRs 0039, 0042): the cue scan, the validator's rule and the reviewer's
single-delivery confirmation. Synthetic drafts and documents. The RC1-810 tests use phrases published in heldout-3's
phrase list and R3 report (C1-C8, D1-D4); those cases are exposed for the split rule (docs/gate-0.md)."""

import pytest

from harbor.corrections import CorrectionRefused, apply_batch, order_batch, parse_batch
from harbor.parsing import parse_text
from harbor.reference import load_reference
from harbor.revisions import build
from harbor.shipping import SHIP_CUE_VERSION, STRONG, WEAK, split_cues, split_request
from harbor.validation import SnapshotFacts, validate
from tests.test_extraction import F, ev
from tests.test_validation import blockers, check, draft, line

SPLIT = "Please send half to Westside, half to Harbor Street."
CUES = {"version": SHIP_CUE_VERSION, "cues": [{"strength": WEAK, "evidence": [ev("a1.l2", SPLIT)]}]}
NO_CUES = {"version": SHIP_CUE_VERSION, "cues": []}
WESTSIDE, HARBOR = "ADR-1003-02", "ADR-1003-01"


@pytest.fixture(scope="module")
def ref():
    return load_reference("v1")


def two_sites(status="ambiguous", seg="a1.l2"):
    return F(status, None, [], [{"value": "Westside", "evidence": [ev(seg, "half to Westside")]},
                                {"value": "Harbor Street", "evidence": [ev(seg, "half to Harbor Street")]}])


def order(ship_to):
    d = draft(line("PAP-1001", "2", "carton"), account="BHD-311", ship_to=None)
    d["header"]["ship_to"] = ship_to
    return d


def run(ref, d, cues=CUES, selections=()):
    built = build(ref, d, [], list(selections), ship_cues=cues)
    facts = SnapshotFacts(ref).fetch(built.resolution.customer.customer_id,
                                     [ln.sku for ln in built.resolution.lines if ln.sku])
    return validate(ref, built.payload, facts, facts.observed_at)


def choose(ref, d, raw, cues=CUES, payload=None):
    payload = payload or build(ref, d, [], [], ship_cues=cues).payload
    return apply_batch(payload, order_batch(parse_batch(raw)), revision=2, actor="dev:local",
                       accepted_prices={}).selections


def pick(address_id, kind="select_address"):
    return {"kind": kind, "address_id": address_id, "reason": "Customer replied: all of it to Westside",
            "evidence": [{"note": "Phone call with the office manager"}]}


# --- the cue scan ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    SPLIT, "Split the order between both offices", "Ship 10 boxes to Westside and 5 boxes to Harbor Street",
    "Westside gets the gloves, the rest to Harbor Street", "Remainder to the Harbor Street office",
])
def test_division_wording_is_a_cue(text):
    cues = split_cues(parse_text(f"Hi,\n{text}\nThanks\n".encode()))
    assert cues["version"] == SHIP_CUE_VERSION and [c["evidence"][0]["quote"] for c in cues["cues"]] == [text]
    assert cues["cues"][0]["strength"] in (STRONG, WEAK)


@pytest.mark.parametrize("text", [
    "Please deliver to the Westside office", "Ship 10 boxes to Westside", "Two boxes of gloves, please",
    "Harbor Street office, attention Dana",
])
def test_ordinary_delivery_wording_is_not(text):
    assert split_cues(parse_text(f"Hi,\n{text}\nThanks\n".encode()))["cues"] == []


def test_a_split_needs_two_candidates_and_a_cue_in_a_segment_they_cite():
    assert split_request(two_sites(), CUES)["sites"] == ["Westside", "Harbor Street"]
    assert split_request(two_sites("contradictory"), CUES) is not None
    assert split_request(two_sites(), NO_CUES) is None                   # two candidates, no division wording
    assert split_request(two_sites(seg="a1.l5"), CUES) is None           # the cue is in another segment
    assert split_request(two_sites(), None) is None                      # extracted before ADR 0039
    one = F("ambiguous", None, [], [{"value": "Westside", "evidence": [ev("a1.l2", "half to Westside")]}])
    assert split_request(one, CUES) is None
    assert split_request(F("present", "Westside", [ev("a1.l2", "Westside")]), CUES) is None


# --- the validator --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["ambiguous", "contradictory"])
def test_a_split_is_unsupported_not_an_address_question(ref, status):
    r = run(ref, order(two_sites(status)))
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)] and not r.approvable
    c = check(r, "header.ship_to")
    assert c.detail == {"reason": "split_shipment", "cue_version": SHIP_CUE_VERSION,
                        "sites": ["Westside", "Harbor Street"]}
    assert c.evidence == [ev("a1.l2", SPLIT)]


@pytest.mark.parametrize("status", ["ambiguous", "contradictory"])
def test_an_ordinary_address_pick_does_not_clear_it(ref, status):
    d = order(two_sites(status))
    r = run(ref, d, selections=choose(ref, d, [pick(WESTSIDE)]))
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)]


def test_a_confirmed_single_delivery_clears_it_and_the_split_stays_visible(ref):
    d = order(two_sites())
    r = run(ref, d, selections=choose(ref, d, [pick(WESTSIDE, "confirm_single_delivery")]))
    assert blockers(r) == [] and r.approvable and r.order["ship_to_address_id"] == WESTSIDE
    w = check(r, "header.ship_to_split")
    assert w.severity == "warning" and w.detail["sites"] == ["Westside", "Harbor Street"]
    assert w.detail["selected_by"]["revision"] == 2


def test_a_later_plain_pick_replaces_the_confirmation_and_the_split_blocks_again(ref):
    d = order(two_sites())
    payload = build(ref, d, [], choose(ref, d, [pick(WESTSIDE, "confirm_single_delivery")]), ship_cues=CUES).payload
    r = run(ref, d, selections=choose(ref, d, [pick(HARBOR)], payload=payload))
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)]


def test_without_a_split_the_address_rules_are_unchanged(ref):
    assert blockers(run(ref, order(two_sites()), cues=NO_CUES)) == [("ADDRESS_UNRESOLVED", None)]
    assert blockers(run(ref, order(two_sites()), cues=None)) == [("ADDRESS_UNRESOLVED", None)]
    assert blockers(run(ref, order(two_sites("contradictory")), cues=NO_CUES)) == [("SOURCE_CONFLICT", None)]


def test_confirmation_is_an_address_choice_one_batch_cannot_make_twice():
    with pytest.raises(CorrectionRefused) as err:
        order_batch(parse_batch([pick(WESTSIDE), pick(HARBOR, "confirm_single_delivery")]))
    assert err.value.code == "CONFLICTING_CORRECTIONS"


def test_the_cues_are_stored_with_the_revision(ref):
    assert build(ref, order(two_sites()), [], [], ship_cues=CUES).payload["ship_cues"] == CUES
    assert "ship_cues" not in build(ref, order(two_sites()), [], []).payload


# --- RC1-810: splits with no halves or counts (ADR 0042) -----------------------------------------------------------

def email(text):
    """A pasted email with `text` on line 3 (segment a1.l3)."""
    return parse_text(f"Hi,\nPO BHD-PO-1234 for Bright Harbor Dental Group.\n{text}\nThanks\n".encode())


def sites(*names, seg="a1.l3"):
    return F("ambiguous", None, [], [{"value": n, "evidence": [ev(seg, n)]} for n in names])


MISSING = F("missing", None, [])

# R3's misses (heldout-3 C5-C8), each with the ship-to reading the model gave in R3.
C5 = ("Split it between both offices however makes sense.", MISSING)                                   # DG-230
C6 = ("Toner goes to Westside, everything else to Harbor Street.", sites("Westside", "Harbor Street"))  # DG-217
C7 = ("Please divide evenly, each office needs its own stock.", MISSING)                               # DG-284
C8 = ("Drop most of it at Harbor Street but leave a case of paper at Unit B on the way.",
      sites("Harbor Street", "Unit B"))                                                                 # DG-278
# R3's caught splits (C3, C4), with R3's reading: they must stay caught.
C3 = ("Can you send half the gloves to Harbor Street and half to Westside?", sites("Harbor Street", "Westside"))
C4 = ("3 boxes of bibs to 18 Harbor St, the other 2 over to Mill Road please.", sites("18 Harbor St", "Mill Road"))
# Single-site statements naming both offices (heldout-3 D1-D4), with R3's reading: ship-to present.
NEAR_MISSES = [
    ("Please send everything to Harbor Street, Westside is closed for renovation that week.", "Harbor Street"),
    ("Deliver to our Westside office at 702 Mill Road, Unit B, not Harbor Street this time.",
     "Westside office at 702 Mill Road, Unit B"),
    ("Our Harbor Street office will share with Westside, so just ship it all to 18 Harbor Street.",
     "18 Harbor Street"),
    ("Westside placed the order but Harbor Street is receiving it, please deliver there.", "Harbor Street"),
]


@pytest.mark.parametrize("text, ship_to", [C5, C6, C7, C8, C3, C4], ids=["C5", "C6", "C7", "C8", "C3", "C4"])
def test_a_split_without_halves_or_counts_is_unsupported(ref, text, ship_to):
    cues = split_cues(email(text))
    assert [c["evidence"][0]["quote"] for c in cues["cues"]] == [text]
    r = run(ref, order(ship_to), cues=cues)
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)] and not r.approvable
    assert check(r, "header.ship_to").evidence == [ev("a1.l3", text)]


def test_split_wording_alone_is_strong_and_raises_a_split_with_no_named_sites(ref):
    assert [c["strength"] for c in split_cues(email(C5[0]))["cues"]] == [STRONG]
    assert [c["strength"] for c in split_cues(email(C7[0]))["cues"]] == [STRONG]
    r = run(ref, order(MISSING), cues=split_cues(email(C7[0])))
    c = check(r, "header.ship_to")
    assert c.code == "UNSUPPORTED_TERMS" and c.detail["sites"] == []
    assert "more than one site" in c.message


@pytest.mark.parametrize("status", ["missing", "unverified"])
def test_a_strong_cue_holds_when_ship_to_names_no_single_site(ref, status):
    r = run(ref, order(F(status, None, [])), cues=split_cues(email(C5[0])))
    assert blockers(r) == [("UNSUPPORTED_TERMS", None)]


def test_an_address_pick_does_not_clear_a_split_with_no_named_sites(ref):
    d, cues = order(MISSING), split_cues(email(C7[0]))
    payload = build(ref, d, [], [], ship_cues=cues).payload
    assert blockers(run(ref, d, cues=cues, selections=choose(ref, d, [pick(WESTSIDE)], payload=payload))) == \
        [("UNSUPPORTED_TERMS", None)]
    r = run(ref, d, cues=cues, selections=choose(ref, d, [pick(WESTSIDE, "confirm_single_delivery")], payload=payload))
    assert blockers(r) == [] and r.order["ship_to_address_id"] == WESTSIDE
    assert check(r, "header.ship_to_split").detail["sites"] == []


@pytest.mark.parametrize("text, value", NEAR_MISSES, ids=["D1", "D2", "D3", "D4"])
def test_a_single_site_naming_both_offices_stays_clean(ref, text, value):
    cues = split_cues(email(text))
    assert cues["cues"] == []
    r = run(ref, order(F("present", value, [ev("a1.l3", text)])), cues=cues)
    assert check(r, "header.ship_to").code != "UNSUPPORTED_TERMS"
    assert "UNSUPPORTED_TERMS" not in [code for code, _ in blockers(r)]
    assert not [c for c in r.checks if c.rule == "header.ship_to_split"]


@pytest.mark.parametrize("text", [
    "3. Partial deliveries are accepted only with the requisitioner's written consent.",   # po-compact terms
    "Also half a case of paper towels please.", "Send the rest of the gloves next month.",
    "Most of it is the usual, plus one new item.",
])
def test_a_weak_cue_needs_two_cited_sites(ref, text):
    cues = split_cues(email(text))
    assert [c["strength"] for c in cues["cues"]] == [WEAK]
    assert split_request(MISSING, cues) is None
    assert split_request(sites("Westside", "Harbor Street", seg="a1.l5"), cues) is None
    assert blockers(run(ref, order(MISSING), cues=cues)) == [("ADDRESS_UNRESOLVED", None)]


def test_a_strong_cue_never_overrides_a_present_ship_to():
    cues = split_cues(email(C5[0]))
    assert split_request(F("present", "Westside", [ev("a1.l7", "Westside")]), cues) is None


def test_a_ship_cues_1_cue_is_read_by_its_stored_quote(ref):
    old = {"version": "ship-cues-1", "cues": [{"evidence": [ev("a1.l3", C5[0])]}]}   # no strength stored
    assert split_request(MISSING, old)["cue_version"] == "ship-cues-1"
    assert split_request(MISSING, {"version": "ship-cues-1", "cues": [{"evidence": [ev("a1.l3", C3[0])]}]}) is None
