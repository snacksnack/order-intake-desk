"""Split-shipment requests (RC1-803, ADR 0039): finding where a document divides one order across delivery sites.

Split shipments are deferred (PRD section 3) and must not be simplified into a one-site order. `split_cues` reads
only the parse, never the model's output, and is versioned (`SHIP_CUE_VERSION`). Like the date cues (ADR 0036) the
result is stored with revision 1 and carried in every later revision's payload. The validator raises a split only
where a cue shares a segment with two or more ship-to candidates, so a division word elsewhere, or two candidates
with no division word, stays an ordinary address question.
"""

import re

from harbor.dates import cue_units
from harbor.parsing import ParsedDocument

SHIP_CUE_VERSION = "ship-cues-1"

_DIVISION = re.compile(r"\b(?:half|halves|split|splitting|rest|remainder|partial|partially|part of)\b")
# A quantity sent to a place: "10 to Westside". Two of them in one unit divide the order.
_PER_SITE = re.compile(r"\b\d+\s+(?:[a-z]+\s+){0,3}to\s")


def _divides(text: str) -> bool:
    t = text.casefold()
    return bool(_DIVISION.search(t)) or len(_PER_SITE.findall(t)) >= 2


def split_cues(doc: ParsedDocument) -> dict:
    """{"version", "cues": [{"evidence": [{"segment", "quote"}]}]}: every unit of the document that divides an order,
    in document order. An empty list means the scan ran and found none."""
    cues = []
    for group in cue_units(doc):
        if _divides(" ".join(s.text for s in group)):
            cues.append({"evidence": [{"segment": s.id, "quote": s.text} for s in group]})
    return {"version": SHIP_CUE_VERSION, "cues": cues}


def split_request(ship_to: dict | None, ship_cues: dict | None) -> dict | None:
    """The split a document states, or None. Needs ship-to read as ambiguous or contradictory with two or more
    candidates, and a cue in a segment those candidates cite. None when the cues were never computed (a revision
    extracted before ADR 0039)."""
    if ship_cues is None or not ship_to or ship_to.get("status") not in ("ambiguous", "contradictory"):
        return None
    candidates = ship_to.get("candidates") or []
    if len(candidates) < 2:
        return None
    cited = {ev.get("segment") for c in candidates for ev in c.get("evidence", []) if ev.get("segment")}
    hits = [cue for cue in ship_cues["cues"] if cited & {ev["segment"] for ev in cue["evidence"]}]
    if not hits:
        return None
    return {"cue_version": ship_cues["version"], "sites": [c.get("value") for c in candidates],
            "evidence": [ev for cue in hits for ev in cue["evidence"]]}
