"""Annotation diagnostic and pack for held-out corpus 4 (RC1-815; ADR 0045). No model calls, no spend.

For each heldout-4 case it runs the deterministic resolver and validator on the extraction a perfect reader would
return (scripts/heldout_2_review.check, unchanged) and lists every disagreement with the canonical answer. A
disagreement is a question for the annotation review, never a correction: this script changes no answer, and no
case is reworded to agree. ADR 0045 Q6: Reid decides the disagreements, or a separate no-repo agent if he
defers (`DECISIONS`).

It writes docs/rc1-815-annotation-pack.md.

    uv run python scripts/heldout_4_review.py             # print disagreements, write the pack
    uv run python scripts/heldout_4_review.py --no-pack   # print only
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.reference import load_reference  # noqa: E402
from harbor.validation import SnapshotFacts  # noqa: E402
from scripts.gen_heldout_4 import PHRASE_NOTES, REJECTED, SEED, SPARES_UNUSED, WHERE, P  # noqa: E402
from scripts.heldout_2_review import check  # noqa: E402
from scripts.heldout_4_firewall import run as firewall  # noqa: E402

MANIFEST = ROOT / "eval" / "manifests" / "heldout-4.json"
PACK = ROOT / "docs" / "rc1-815-annotation-pack.md"

# Why the diagnostic cannot judge some cases: it passes no parsed document, so rules that scan the document's text
# (split requests, timing written in PDF notes) cannot fire in it. These are listed apart, not decided.
def _diagnostic_limit(case: dict) -> bool:
    return any(t[0] == "C" and t in WHERE for t in case["recipe"]) or \
        any(t in ("A7", "A9") for t in case["recipe"])


# Questions the builder flagged. Each needs Reid's decision (ADR 0045 Q6).
QUESTIONS = [
    ("Q-A", "Split delivery: key and companions",
     "A split request is annotated `UNSUPPORTED_TERMS` on `(order, ship_to)`, as heldout-3 decided (its pack Q-A). "
     "Email splits expect no ship-to and no ADDRESS_UNRESOLVED; PDF splits keep the printed Deliver-to block (the "
     "Main office). Same reading as heldout-3, or change it?"),
    ("Q-B", "PDF line phrases sit in table cells",
     "A PO line is a table row, so each group E, F, H and I phrase placed on a PDF has its words split across the "
     "description, quantity and unit cells, in the phrase's own order (`PDF_ROWS`). The full phrase is not one "
     "string in the document. Accept, or keep those phrases out of PDFs?"),
    ("Q-C", "Phrases that do not read as their group label",
     "Kept verbatim and annotated by Gate 0 section 2: E4 (fine multiplier, but 30 boxes of medium gloves against 4 "
     "on hand: INSUFFICIENT_STOCK), I6 (no packaging row holds 144 fine blue pens: UNKNOWN_UNIT), F14 and H5 "
     "('Legal pads' fits two products: AMBIGUOUS_PRODUCT beside the quantity or unit blocker), F5 and F10 (a size "
     "as the quantity and no unit: two blockers). Keep these annotations?"),
    ("Q-D", "Timing written in PDF notes",
     "A7 and A9 put vague timing in the PDF notes, so the requested-date field gold is missing while the order still "
     "expects REQUESTED_DATE_UNSUPPORTED. B3 puts a written date in the notes; its field gold is the date as written "
     "there and the delivery line is left off. Accept?"),
    ("Q-E", "Spare informal names with no common unit",
     "G4 was rejected (it resolves to one product). Its replacement G21, and G23, have no unit every candidate comes "
     "in, so each is annotated AMBIGUOUS_PRODUCT and UNKNOWN_UNIT on the line (AT-07) and kept to one-name cases."),
    ("Q-F", "Eight informal names rejected by the firewall rule",
     "ADR 0045 rejects any phrase with a verbatim hit. G1, G8, G11, G15, G17, G19, G25 and G33 are everyday words "
     "('folders', 'gloves', 'clips', 'sticky notes') that already appear in tests, ADRs, reference/v1 or heldout-3's "
     "phrases. The builder applied the rule as written. G26 ('batteries') is rejected too: it is a catalog word "
     "(heldout-3's rule: no informal name in a reference table). More email blockers of other types fill the plan. "
     "Restoring any of them would need your call."),
]

# Disagreements between the answer and the pipeline on a perfect reading. The builder's reading follows Gate 0; the
# decision is Reid's.
DISAGREEMENTS = [
    ("X1", ["B1", "B5"], "Written dates the pipeline does not read",
     "'March fifteenth, two thousand twenty-seven' and 'April the first, 2027' are exact dates in words. Gate 0: a "
     "written-out date is a date. Answer: `ready` with the ISO date. The pipeline raises "
     "REQUESTED_DATE_UNSUPPORTED."),
    ("X2", ["D6"], "The Westside office named by its street",
     "'Send it all to Mill Road, Unit B' names the Westside office's address on file (702 Mill Road, Unit B). "
     "Answer: ADR-1003-02, `ready`. The pipeline raises ADDRESS_UNRESOLVED."),
    ("X3", ["H5"], "No unit on an unresolved line",
     "Gate 0: a line with no unit written takes one only from the item mapping or a pack count; otherwise "
     "UNKNOWN_UNIT. Answer: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT. The pipeline raises only AMBIGUOUS_PRODUCT."),
    ("X4", ["I4", "I5", "I6"], "A pack count in an email line",
     "The extraction contract keeps a pack count in the description (docs/schemas/examples/SD-02: 'Crayons 24 ct'). "
     "Answer: I4 5 cases and I5 2 boxes (`ready`), I6 UNKNOWN_UNIT. On that reading the pipeline finds no product "
     "for the words and raises AMBIGUOUS_PRODUCT."),
    ("X5", ["G6", "G7", "G14", "G34"], "Informal names whose written unit the pipeline doubts",
     "The answer's candidates all come in the written unit (cartons, binders, cartridges, reams), so the answer has "
     "AMBIGUOUS_PRODUCT only. The pipeline's own candidates include one that lacks the unit and add UNKNOWN_UNIT "
     "(AT-07)."),
    ("X6", ["F3", "F5"], "A PDF row with no stated amount",
     "'10-12 pads' and '8.5 x 11' leave the amount cell blank because no amount follows from them. Answer: "
     "INVALID_QUANTITY (and UNKNOWN_UNIT on F5). The pipeline also raises TOTAL_MISMATCH on the subtotal: a line "
     "with no amount whose amount cannot be calculated leaves the subtotal unverifiable."),
]

# Reid deferred the pack (2026-12-13), so per ADR 0045 Q6 a separate no-repo agent decided every item from the
# rules and case text alone (eval/heldout/decisions-heldout-4.md). Decisions are quoted in short form.
DECIDED = ("2026-12-13 by a separate agent (Reid deferred; ADR 0045 Q6): 11 items keep the annotation, X6 changes "
           "it. Frozen: the manifest is pinned in tests/test_freeze.py at a56c1a3")
DECISIONS: dict[str, str] = {
    "Q-A": "keep. A split is UNSUPPORTED_TERMS on (order, ship_to); an address pick does not clear it, and the "
           "second site gets no address blocker of its own.",
    "Q-B": "accept. The line is scored on its cells (quantity, unit, catalog number), not on the authored phrase.",
    "Q-C": "keep all six: E4 INSUFFICIENT_STOCK (30 boxes against 4); I6 UNKNOWN_UNIT (no 144 row on PEN-2004); "
           "F14 AMBIGUOUS_PRODUCT and INVALID_QUANTITY; H5 AMBIGUOUS_PRODUCT and UNKNOWN_UNIT; F5 and F10 "
           "INVALID_QUANTITY and UNKNOWN_UNIT.",
    "Q-D": "accept. Vague timing in the notes blocks with the field missing; B3 carries 2027-11-09.",
    "Q-E": "keep. One candidate of each pair (MKR-2202, MKR-2205) has no box, so AT-07 gives UNKNOWN_UNIT.",
    "Q-F": "keep all rejections. The rule rejects a phrase with a hit and never rewords it.",
    "X1": "the answer stands: both are exact dates (2027-03-15, 2027-04-01), no date blocker.",
    "X2": "the answer stands: ADR-1003-02, matched by street line; Harbor Street is named only as the past mistake.",
    "X3": "the answer stands: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT (no mapping, no pack count, no default).",
    "X4": "the answer stands: I4 5 cases of BRK-7005, I5 2 boxes of MKR-2201, I6 UNKNOWN_UNIT.",
    "X5": "the answer stands: every candidate comes in the written unit, so AMBIGUOUS_PRODUCT only.",
    "X6": "**the answer changes**: TOTAL_MISMATCH on the stated subtotal is added to LF-513 and LF-515, because an "
          "amount that cannot be calculated leaves the subtotal unverifiable. LF-515 now carries 3 blockers, the "
          "one case over ADR 0045's cap of 2; it is kept, not reworded, and disclosed.",
}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-pack", action="store_true")
    args = ap.parse_args()
    ref = load_reference("v1")
    facts = SnapshotFacts(ref)
    manifest = json.loads(MANIFEST.read_text())
    cases = [json.loads((ROOT / c["canonical_path"]).read_text()) for c in manifest["cases"]]
    results = {c["case_id"]: check(c, ref, facts) for c in cases}
    differ = {cid: r["diffs"] for cid, r in results.items() if r["diffs"]}
    for cid, d in differ.items():
        print(f"{cid}: " + "; ".join(d))
    print(f"{len(cases) - len(differ)} of {len(cases)} cases agree with the deterministic pipeline "
          "on a perfect reading")
    if not args.no_pack:
        write_pack(cases, differ, firewall())
        print(f"wrote {PACK.relative_to(ROOT)}")
    return 0


def write_pack(cases: list[dict], differ: dict, fw: dict) -> None:
    by_id = {c["case_id"]: c for c in cases}
    phrase_case = {t: c["case_id"] for c in cases for t in c["recipe"] if t in WHERE}
    blockers = Counter((e["code"], "PDF" if c["format"] == "pdf" else "email")
                       for c in cases for e in c["expected"]["exceptions"])
    explained = {phrase_case[k] for _, ks, _, _ in DISAGREEMENTS for k in ks if k in phrase_case}
    limited = sorted(cid for cid in differ if _diagnostic_limit(by_id[cid]))
    other = sorted(cid for cid in differ if cid not in explained and cid not in limited)
    status = (f"**Status: decided {DECIDED}.**" if DECIDED else
              "**Status: awaiting Reid's decisions (ADR 0045 Q6). Not frozen.**")
    out = ["# RC1-815 annotation pack: `heldout-4`", "",
           "Generated by `scripts/heldout_4_review.py`. Do not edit; a correction goes into `scripts/gen_heldout_4.py` "
           "and the pack is regenerated.", "",
           f"{status} No answer changed in the diagnostic. No model has seen any `heldout-4` case.", "",
           "## Provenance", "",
           "- **Edge phrases.** The 132 phrasings in `eval/heldout/phrases-heldout-4.md` were written by a separate "
           "agent told to use no tools (its task record shows none) and given no repository access, from a rules-only "
           "brief. **Not an independent human source.** The builder wrote no edge phrasing and no near miss.",
           "- **Builder.** The session that wrote these answers had read the Gate 0 change log's G4 entries (a few cue "
           "examples from RC1-810/811) and R3's miss counts by kind (`docs/rc1-815-inventory.md` section 5). It did "
           "not open the date, split, quantity or resolution code, their tests, ADRs 0036-0039 or 0042-0044, the "
           "RC1-811/812 replays, R3's miss details, or any closed split's case or gold file.",
           "- **Decisions.** Reid deferred the pack, so a separate agent decided every item (ADR 0045 Q6). Its only "
           "tool use was reading one brief outside the repository (`eval/heldout/decision-brief-heldout-4.md`: the "
           "Gate 0 rules, reference/v1 tables and the parsed case text, with the two readings of each disagreement "
           "unattributed). Its answer is kept verbatim in `eval/heldout/decisions-heldout-4.md`. **Independent of the "
           "builder session, not of Claude.**",
           f"- **Details** are drawn with `random.Random({SEED})`. Every case passes `assert_distinct_products`.", "",
           "## Composition", "",
           f"{len(cases)} cases; {sum(blockers.values())} expected blockers (floor 260); "
           f"{sum(1 for c in cases if c['expected']['exceptions'])} blocked, "
           f"{sum(1 for c in cases if len(c['expected']['exceptions']) == 2)} with two, "
           f"{sum(1 for c in cases if len(c['expected']['exceptions']) == 3)} with three (X6); "
           f"{sum(1 for c in cases if not c['expected']['exceptions'])} clean; "
           f"{sum(1 for c in cases if c['size_band'] == 'reference')} reference size.", "",
           "| Type | PDF | Email | Total |", "|---|---|---|---|"]
    for code in sorted({k for k, _ in blockers}):
        p, e = blockers[(code, "PDF")], blockers[(code, "email")]
        out.append(f"| {code} | {p} | {e} | {p + e} |")
    out += ["", "## Rejected phrases", ""]
    out += [f"- **{k}** ({P[k]!r}): {why}" for k, why in REJECTED.items()]
    out += [f"- Unused spare: {', '.join(SPARES_UNUSED)}.", "",
            "## Firewall check", "",
            f"`scripts/heldout_4_firewall.py` looked for all {fw['phrases']} phrases, verbatim and normalized, in "
            f"{sum(fw['files_read'].values())} files ({', '.join(f'{a}: {n}' for a, n in fw['files_read'].items())}). "
            f"Used phrases with a verbatim hit: {', '.join(fw['used_with_verbatim_hit']) or 'none'}. "
            f"Normalized-only hits on used phrases: "
            f"{', '.join(k for k, h in fw['hits'].items() if k not in REJECTED and not h['verbatim']) or 'none'} "
            "(listed; G26 is rejected separately because the name is in the catalog).", "",
            "## Questions", ""]
    for qid, title, text in QUESTIONS:
        out += [f"### {qid}. {title}", "", text, "", f"**Decision:** {DECISIONS.get(qid, '_open_')}", ""]
    out += ["## Disagreements with the pipeline on a perfect reading", "",
            f"{len(cases) - len(differ)} of {len(cases)} cases agree.", ""]
    for xid, ks, title, text in DISAGREEMENTS:
        ids = ", ".join(f"{phrase_case[k]} ({k})" for k in ks if k in phrase_case)
        out += [f"### {xid}. {title}", "", f"Cases: {ids}.", "", text, "",
                f"**Decision:** {DECISIONS.get(xid, '_open_')}", ""]
    if other:
        out += ["### Not yet explained", "", *[f"- {cid}: {'; '.join(differ[cid])}" for cid in other], ""]
    out += ["## The diagnostic cannot judge these", "",
            "It passes no parsed document, so split requests and timing written in PDF notes cannot fire. Their "
            "answers stand on the business rule; R4 measures them.", "",
            ", ".join(limited) + ".", "",
            "## Phrase notes", "", *[f"- **{k}**: {v}" for k, v in PHRASE_NOTES.items()], "",
            "## Where each phrase went", "", "| Phrase | Case | Text |", "|---|---|---|"]
    for k in P:
        out.append(f"| {k} | {phrase_case.get(k, 'not used')} | {P[k].replace('|', '/')} |")
    PACK.write_text("\n".join(out) + "\n")


if __name__ == "__main__":
    sys.exit(main())
