"""Split-shipment requests (RC1-803, RC1-810; ADRs 0039, 0042): finding where a document divides one order across
delivery sites.

Split shipments are deferred (PRD section 3) and must not be simplified into a one-site order. `split_cues` reads
only the parse, never the model's output, and is versioned (`SHIP_CUE_VERSION`). Like the date cues (ADR 0036) the
result is stored with revision 1 and carried in every later revision's payload.

A cue is strong or weak (ADR 0042). A strong cue ("split it between both offices", "divide evenly") states a
division on its own, so it raises a split wherever ship-to was not read as one site. A weak cue ("the rest",
"everything else", "partial", a count per site) can also be a quantity or a terms clause ("Partial deliveries are
accepted..."), so it raises a split only where it shares a segment with two or more ship-to candidates.
"""

import re

from harbor.dates import cue_units
from harbor.parsing import ParsedDocument

SHIP_CUE_VERSION = "ship-cues-2"

_STRONG = re.compile(r"\b(?:split|splitting|divide|divided|dividing|evenly|each (?:office|site|location)s?)\b")
# "half" stays weak: "half a case" is a quantity, not a split (ADR 0042).
_WEAK = re.compile(r"\b(?:half|halves|rest|remainder|partial|partially|part of|everything else|most of (?:it|them))\b")
# A quantity sent to a place: "10 to Westside". Two of them in one unit divide the order.
_PER_SITE = re.compile(r"\b\d+\s+(?:[a-z]+\s+){0,3}to\s")

STRONG, WEAK = "strong", "weak"


def strength(text: str) -> str | None:
    """How firmly `text` divides an order: STRONG, WEAK, or None for no division wording."""
    t = text.casefold()
    if _STRONG.search(t):
        return STRONG
    if _WEAK.search(t) or len(_PER_SITE.findall(t)) >= 2:
        return WEAK
    return None


def split_cues(doc: ParsedDocument) -> dict:
    """{"version", "cues": [{"strength", "evidence": [{"segment", "quote"}]}]}: every unit of the document that divides
    an order, in document order. An empty list means the scan ran and found none."""
    cues = []
    for group in cue_units(doc):
        found = strength(" ".join(s.text for s in group))
        if found:
            cues.append({"strength": found, "evidence": [{"segment": s.id, "quote": s.text} for s in group]})
    return {"version": SHIP_CUE_VERSION, "cues": cues}


def _strength_of(cue: dict) -> str | None:
    # A `ship-cues-1` cue carries no strength: read it from its stored quotes, so a split stated with no named sites
    # in a case extracted before ADR 0042 is held on revalidation too.
    return cue.get("strength") or strength(" ".join(ev.get("quote", "") for ev in cue["evidence"]))


def split_request(ship_to: dict | None, ship_cues: dict | None) -> dict | None:
    """The split a document states, or None. Never when ship-to was read as one present site, or when the cues were
    never computed (before ADR 0039). Otherwise a strong cue anywhere raises it, and a weak cue raises it when it
    shares a segment with two or more ambiguous or contradictory ship-to candidates. `sites` names those candidates;
    it is empty when the model named fewer than two."""
    if ship_cues is None or not ship_to or ship_to.get("status") in (None, "present"):
        return None
    candidates = ship_to.get("candidates") or []
    several = ship_to["status"] in ("ambiguous", "contradictory") and len(candidates) >= 2
    cited = {ev.get("segment") for c in candidates for ev in c.get("evidence", []) if ev.get("segment")} \
        if several else set()
    hits = [cue for cue in ship_cues["cues"]
            if _strength_of(cue) == STRONG or cited & {ev["segment"] for ev in cue["evidence"]}]
    if not hits:
        return None
    return {"cue_version": ship_cues["version"], "sites": [c.get("value") for c in candidates] if several else [],
            "evidence": [ev for cue in hits for ev in cue["evidence"]]}
