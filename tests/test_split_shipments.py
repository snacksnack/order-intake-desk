"""Split-shipment requests (RC1-803, ADR 0039): the cue scan, the validator's rule and the reviewer's single-delivery
confirmation. Synthetic drafts and documents only; no held-out data."""

import pytest

from harbor.corrections import CorrectionRefused, apply_batch, order_batch, parse_batch
from harbor.parsing import parse_text
from harbor.reference import load_reference
from harbor.revisions import build
from harbor.shipping import SHIP_CUE_VERSION, split_cues, split_request
from harbor.validation import SnapshotFacts, validate
from tests.test_extraction import F, ev
from tests.test_validation import blockers, check, draft, line

SPLIT = "Please send half to Westside, half to Harbor Street."
CUES = {"version": SHIP_CUE_VERSION, "cues": [{"evidence": [ev("a1.l2", SPLIT)]}]}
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
