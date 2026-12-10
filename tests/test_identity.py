"""Business identity and the repeat comparison (RC1-745), without a database and without model spend.

The measurement at the bottom replays the frozen Haiku 5.5 (effort medium) dev extractions through resolution and the
terms comparison. It is the number ADR 0017 reports; change it only with the ADR.
"""

import copy
import itertools
import json
from collections import Counter
from pathlib import Path

import pytest

from harbor.identity import (
    Key,
    compare,
    identity_of,
    material_terms,
    normalize_po,
    revision_refusal,
)
from harbor.reference import load_reference
from harbor.resolution import resolve
from scripts.measure_resolution import EFFORT, MODEL, RUNS, senders

ROOT = Path(__file__).resolve().parent.parent
REF = load_reference("v1")


def runs() -> list[dict]:
    rows = [json.loads(x) for x in RUNS.read_text().splitlines() if x.strip()]
    return [r for r in rows if r["model"] == MODEL and r["effort"] == EFFORT and r.get("extraction")]


def canonical(case: str) -> dict:
    return json.loads((ROOT / "eval" / "canonical" / f"{case}.json").read_text())


def revision(run: dict) -> dict:
    draft = copy.deepcopy(run["extraction"])
    return {"draft": draft, "resolution": resolve(REF, draft, senders(canonical(run["case"]))).to_json()}


@pytest.fixture(scope="module")
def dg04() -> tuple[dict, dict]:
    """DG-04's first message and its resend (a quoted reply: different bytes, same order), first repeat."""
    one = next(r for r in runs() if r["case"] == "DG-04" and r["artifact"] == "message-1.eml" and r["repeat"] == 1)
    two = next(r for r in runs() if r["case"] == "DG-04" and r["artifact"] == "message-2.eml" and r["repeat"] == 1)
    return revision(one), revision(two)


def rebuilt(payload: dict) -> dict:
    """Resolve the (edited) draft again, as a new revision would."""
    return {"draft": payload["draft"], "resolution": resolve(REF, payload["draft"], ["dana.whitfield@"
                                                                                      "brightharbordental.example"])
            .to_json()}


def present(value: str, seg: str = "a1.l9") -> dict:
    return {"status": "present", "value": value, "evidence": [{"segment": seg, "quote": value}], "candidates": [],
            "note": None}


# --- PO normalization ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("written", "normalized"), [
    ("  BHD-PO-1192 ", "bhd-po-1192"),          # trim and case-fold
    ("ＢＨＤ－ＰＯ－１１９２", "bhd-po-1192"),       # NFKC: full-width letters, digits and hyphen
    ("000451", "000451"),                        # leading zeros kept
    ("PO  4510\t7", "po 4510 7"),                # internal whitespace runs become one space
    ("WM-PO-24/0187", "wm-po-24/0187"),          # punctuation kept
    ("Straße 1", "strasse 1"),                   # full case-folding, not lower()
])
def test_po_normalization(written, normalized):
    assert normalize_po(written) == normalized


def test_punctuation_and_zeros_make_different_pos():
    assert len({normalize_po(p) for p in ("PO-000451", "PO 000451", "PO-451", "PO000451")}) == 4


# --- identity --------------------------------------------------------------------------------------------------------

def test_identity_needs_a_resolved_customer_and_a_present_po(dg04):
    first, _ = dg04
    key, parts = identity_of("harbor", first)
    assert key == Key("harbor", "CUS-1003", "bhd-po-1192")
    assert parts["po_original"] == "BHD-PO-1192" and parts["po_norm_version"] == "po-norm-1"

    no_customer = copy.deepcopy(first)
    no_customer["resolution"]["customer"].update(status="unresolved", customer_id=None)
    assert identity_of("harbor", no_customer)[0] is None          # never matched by PO alone

    for status in ("missing", "ambiguous", "contradictory", "unverified"):
        po = copy.deepcopy(first)
        po["draft"]["header"]["po_number"] = {**po["draft"]["header"]["po_number"], "status": status}
        assert identity_of("harbor", po)[0] is None, status


def test_equal_pos_from_different_customers_are_different_identities(dg04):
    first, _ = dg04
    other = copy.deepcopy(first)
    other["resolution"]["customer"]["customer_id"] = "CUS-1001"
    assert identity_of("harbor", first)[0] != identity_of("harbor", other)[0]
    assert identity_of("harbor", first)[0] != identity_of("other-distributor", first)[0]


# --- the repeat comparison -------------------------------------------------------------------------------------------

def test_the_dg04_resend_is_a_proven_repeat(dg04):
    first, resend = dg04
    out = compare(material_terms(resend), material_terms(first))
    assert out == {"repeat": True, "provable": True, "differs": [], "gaps": {"this": [], "logical": []}}


def _edited(first: dict, edit) -> dict:
    changed = copy.deepcopy(first)
    edit(changed["draft"])
    return rebuilt(changed)


@pytest.mark.parametrize(("name", "edit", "differs"), [
    ("freight added", lambda d: d["charges"].append({"label": present("Freight"), "amount": present("$12.00")}),
     ["charges"]),
    ("zero freight added", lambda d: d["charges"].append({"label": present("Freight"), "amount": present("$0.00")}),
     ["charges"]),
    ("currency CAD", lambda d: d["header"].update(currency=present("CAD")), ["currency", "lines"]),  # prices too
    ("currency stated", lambda d: d["header"].update(currency=present("USD")), ["currency"]),
    ("stated subtotal", lambda d: d["header"].update(stated_subtotal=present("$80.00")), ["stated_subtotal"]),
    ("quantity", lambda d: d["lines"][0].update(quantity=present("3")), ["lines"]),
    ("quoted price", lambda d: d["lines"][0].update(unit_price=present("$31.35")), ["lines"]),
    ("stated amount", lambda d: d["lines"][1].update(amount=present("$10.83")), ["lines"]),
    ("requested date", lambda d: d["header"].update(requested_date=present("2027-01-04")), ["requested_date"]),
    ("extra line", lambda d: d["lines"].append(copy.deepcopy(d["lines"][1])), ["lines"]),
])
def test_any_material_change_is_not_a_repeat(dg04, name, edit, differs):
    first, _ = dg04
    out = compare(material_terms(_edited(first, edit)), material_terms(first))
    assert not out["repeat"] and out["differs"] == differs, name


def test_prices_compare_as_canonical_decimals_and_keep_their_wording(dg04):
    first, _ = dg04
    a = _edited(first, lambda d: d["lines"][0].update(unit_price=present("$31.35")))
    b = _edited(first, lambda d: d["lines"][0].update(unit_price=present("31.350")))
    ta, tb = material_terms(a), material_terms(b)
    assert compare(ta, tb)["repeat"]
    priced = next(ln for ln in ta["terms"]["lines"] if ln["unit_price"]["amount"])
    assert priced["unit_price"] == {"state": "present", "amount": "31.35", "currency": "USD", "per": "case"}
    assert {w["unit_price"] for w in ta["wording"]["lines"]} == {"$31.35", None}
    assert {w["unit_price"] for w in tb["wording"]["lines"]} == {"31.350", None}


def test_reordered_lines_are_the_same_order(dg04):
    first, _ = dg04
    swapped = _edited(first, lambda d: d["lines"].reverse())
    assert compare(material_terms(swapped), material_terms(first))["repeat"]


@pytest.mark.parametrize(("name", "edit"), [
    ("ambiguous quantity", lambda d: d["lines"][0].update(quantity={**d["lines"][0]["quantity"],
                                                                    "status": "ambiguous"})),
    ("unverified price", lambda d: d["lines"][0].update(unit_price={**present("$31.35"), "status": "unverified"})),
    ("contradictory date", lambda d: d["header"].update(requested_date={**present("2027-01-04"),
                                                                        "status": "contradictory"})),
    ("unparseable subtotal", lambda d: d["header"].update(stated_subtotal=present("about eighty"))),
    ("unresolved product", lambda d: d["lines"][0].update(description=present("the usual stuff"))),
])
def test_without_verified_terms_nothing_is_a_proven_repeat(dg04, name, edit):
    first, _ = dg04
    gap = _edited(first, edit)
    out = compare(material_terms(gap), material_terms(gap))      # even against itself
    assert not out["repeat"] and not out["provable"] and out["gaps"]["this"], name


# --- the freeze (AP-05) ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("status", "expected"), [
    ("draft_ready", None),
    ("approved", (409, "CASE_FROZEN")),            # the freeze starts when approval commits the intent
    ("submitting", (409, "CASE_FROZEN")),
    ("outcome_unknown", (409, "CASE_FROZEN")),
    ("submission_hold", (409, "CASE_FROZEN")),      # RC1-748: held with an open intent, PO still reserved
    ("submitted", (422, "EXTERNAL_AMENDMENT_REQUIRED")),
    ("rejected", (409, "CASE_REJECTED")),
    ("submission_rejected", (409, "REOPEN_REQUIRES_PROOF")),
    ("linked_repeat", (409, "CASE_IS_REPEAT")),
    ("received", (409, "NO_DRAFT")),
    ("extracting", (409, "NO_DRAFT")),
    ("technical_hold", (409, "NO_DRAFT")),
    ("needs_manual", (409, "NO_DRAFT")),
])
def test_only_a_draft_ready_case_takes_a_revision(status, expected):
    refusal = revision_refusal(status)
    assert (None if refusal is None else (refusal.status, refusal.code)) == expected


# --- measurement: the frozen dev extractions -------------------------------------------------------------------------

def test_measured_repeat_comparison_on_frozen_dev_extractions():
    """Every pair of frozen runs that claims the same identity. Pairs come from re-extracting one document (three
    repeats per case) and from DG-04's resend. There are no cross-case pairs: every dev case has its own PO.

    - DG-04: all 15 pairs, including the 9 message-1 / message-2 pairs, are proven repeats.
    - LF-01 and LF-03: 4 of 6 pairs differ only in the currency state: the extractor reads a bare "$" as present in
      some runs and missing in others. A re-extracted resend of the same PDF would go to amendment review (the safe
      direction); an identical upload never re-extracts, it is an artifact repeat.
    - DG-02, SD-02, SD-04: 9 pairs are unprovable by design (an ambiguous product, a contradictory ship-to, a
      discontinued item), so they would go to review, never auto-link.
    """
    revs = []
    for run in runs():
        exp = canonical(run["case"])["expected"]
        if exp is None or exp.get("outcome") == "rejected_input":
            continue
        rev = revision(run)
        revs.append((run["case"], run["artifact"], identity_of("harbor", rev)[0], material_terms(rev)))
    assert len(revs) == 36
    outcome, cross_case, dg04_resend = Counter(), 0, Counter()
    for a, b in itertools.combinations(revs, 2):
        if a[2] is None or a[2] != b[2]:
            continue
        cross_case += a[0] != b[0]
        out = compare(a[3], b[3])
        kind = "repeat" if out["repeat"] else ("unprovable" if not out["provable"] else "differs:" +
                                               ",".join(out["differs"]))
        outcome[(a[0], kind)] += 1
        if a[0] == "DG-04" and a[1] != b[1]:
            dg04_resend[kind] += 1
    assert cross_case == 0
    assert dg04_resend == {"repeat": 9}
    assert outcome == {
        ("DG-02", "unprovable"): 3, ("DG-03", "repeat"): 3, ("DG-04", "repeat"): 15,
        ("LF-01", "repeat"): 1, ("LF-01", "differs:currency"): 2, ("LF-02", "repeat"): 3,
        ("LF-03", "repeat"): 1, ("LF-03", "differs:currency"): 2, ("LF-04", "repeat"): 3,
        ("SD-01", "repeat"): 3, ("SD-02", "unprovable"): 3, ("SD-04", "unprovable"): 3,
    }
    # DG-01 has no PO, so it claims no identity and is never matched.
    assert all(k is None for c, _, k, _ in revs if c == "DG-01")
