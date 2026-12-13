"""Annotation diagnostic and pack for held-out corpus 3 (RC1-809; ADR 0041). No model calls, no spend.

For each heldout-3 case it runs the deterministic resolver and validator on the extraction a perfect reader would
return (scripts/heldout_2_review.check, unchanged: PDF gold from pdf_gold, email gold from eval/extraction/heldout-3/,
pasted email with no sender) and lists every disagreement with the canonical answer. A disagreement is a question for
the annotation review, never a correction: this script changes no answer, and no case is reworded to agree.

It writes docs/rc1-809-annotation-pack.md: provenance, composition, where each phrase went and how it was annotated,
the rejected phrases, the firewall check, the questions flagged before review, the disagreements, and every
expected blocker and abstention by case with its evidence.

    uv run python scripts/heldout_3_review.py             # print disagreements, write the pack
    uv run python scripts/heldout_3_review.py --no-pack   # print only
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
from scripts.gen_heldout_3 import (  # noqa: E402
    PHRASE_NOTES,
    REJECTED,
    SEED,
    SPARES_UNUSED,
    P,
)
from scripts.heldout_2_review import check  # noqa: E402
from scripts.heldout_3_firewall import run as firewall  # noqa: E402

MANIFEST = ROOT / "eval" / "manifests" / "heldout-3.json"
PACK = ROOT / "docs" / "rc1-809-annotation-pack.md"
PLAN = {"AMBIGUOUS_PRODUCT": (8, 18), "PRICE_MISMATCH": (20, 0), "TOTAL_MISMATCH": (18, 0),
        "SOURCE_CONFLICT": (0, 18), "PO_MISSING_OR_COLLISION": (0, 10), "UNKNOWN_UNIT": (4, 8),
        "INSUFFICIENT_STOCK": (6, 6), "ADDRESS_UNRESOLVED": (4, 8), "UNSUPPORTED_TERMS": (10, 6),
        "INVALID_QUANTITY": (6, 6), "REQUESTED_DATE_UNSUPPORTED": (4, 10)}

# Questions the builder flagged before seeing the diagnostic. Each needs a decision; the builder made none of them.
QUESTIONS = [
    ("Q-A", "Split delivery: which key, and is it the only blocker?",
     "A split request is annotated `UNSUPPORTED_TERMS` on `(order, ship_to)`: PRD section 3 makes it unsupported, "
     "and the Gate 0 change log (RC1-803) says an address choice does not clear it. The field name `ship_to` is the "
     "builder's choice; the scorer matches on `(code, line, field)`, so a different field in the app counts as a "
     "miss plus an extra block. Email splits expect no ship-to (`null`) and no ADDRESS_UNRESOLVED. PDF splits (C1, "
     "C2) keep the printed Deliver-to block, the Main office, as `ADR-1001-01`. Cases: LF with C1/C2, DG with C3-C8."),
    ("Q-B", "A line with no unit written (E1, E3)",
     "E1 `qty: x12` is annotated 12 boxes (GLV-7102's base and price unit), which makes it INSUFFICIENT_STOCK (4 on "
     "hand). E3 `500 ct, ×6` is annotated 6 cases, because MED-9202's case is 500 bibs. Neither has a rule in Gate 0 "
     "sections 1-2. The alternative is UNKNOWN_UNIT on both lines (no unit, so no packaging to read)."),
    ("Q-C", "Group E phrases that are not clean",
     "E1, E2 and E4 were written as fine multiplier quantities, but reference/v1 turns them into blockers: E1 is "
     "short of stock, E2 `Copy paper, letter` fits three products, E4 names an HP cartridge Harbor does not sell. They "
     "are kept verbatim and annotated by the business rule, so the 16 planned near misses become 17 (E3 adds one "
     "to email) and AMBIGUOUS_PRODUCT has 29, not 26. Keep, or drop them from the set?"),
    ("Q-D", "Informal names that point to one product",
     "G2 `purple gloves, size S` (size S is small), G3 `paper bibs`, G5 and G6 (the only cup is a 12 oz hot cup), G7 "
     "`Cavi wipes` and G8 (Harbor sells one wipe), G13 `K-cups` and G14 `coffee pods, the dark roast` (one coffee, "
     "medium roast), G11 `ink for the front printer` (one inkjet cartridge), G16 `the pink sticky notes` (pastels "
     "only). Each is annotated AMBIGUOUS_PRODUCT under ADR 0034 section 2's rule (a name in no reference table is an "
     "abstention; the resolver never picks for the reviewer). A person might pick the one product."),
    ("Q-E", "Quantities that might be read as a count (F2)",
     "F2 `2 x 500` for patient bibs could be read as 2 cases of 500. Annotated INVALID_QUANTITY, as the phrase group "
     "says. F4 `Copy paper, qty: 8.5 x 11` also carries AMBIGUOUS_PRODUCT, so it has two blockers on one line."),
    ("Q-F", "Vague dates that are almost dates",
     "A3 `Week of April 12, 2027` names a week, not a day. A9 `By the end of the month` resolves to a calendar day "
     "only relative to the send date. A12 `Within 10 business days` likewise. All three are annotated "
     "REQUESTED_DATE_UNSUPPORTED with no requested date, as the phrase group says. The PDF date phrases (A1-A4) "
     "replace the `Please deliver by` line, so the label is the customer's own."),
    ("Q-G", "Near misses written by the builder",
     "The 6 PDF near misses are the builder's, not from the phrase list: 3 written-out requested dates (`Please "
     "deliver by January 19, 2027` form) and 3 past quotes at the current price (`Prices as quoted on Harbor quote "
     "HQ-4xxx dated June 2, 2026`). The 11 email near misses all come from the list (B1-B6, D1-D4, E3)."),
    ("Q-H", "Brand names in the phrases",
     "G7 `Cavi wipes`, G6 `Dixie cups`, G13 `K-cups`, G12 `the big Brother` and E4 `HP 58A` name real brands, as a "
     "customer would. They are kept verbatim. No real organization appears as a party: the customers, vendor, "
     "people and addresses stay fictional."),
]

# Written after the diagnostic ran: the builder's reading of each disagreement, grouped. Decisions are blank.
DISAGREEMENTS = [
    ("X1", "An informal name written with a unit",
     ["DG-207", "DG-215", "DG-221", "DG-268", "DG-277"],
     "The pipeline adds UNKNOWN_UNIT to the abstained line. The answer expects none: the unit written (boxes, cases, "
     "packs) is one every product a person could mean comes in, the same rule `heldout-2` used for its informal "
     "names. Each case is blocked either way, so the outcome agrees; the scorer would count an extra block. Other "
     "informal lines with a unit (G5-G8, G14, G18) raised nothing."),
    ("X2", "No unit written (Q-B)",
     ["DG-212", "DG-239"],
     "The field gold leaves the unit unscored, so the perfect reading has none, and the pipeline raises UNKNOWN_UNIT. "
     "DG-212 (E3, a clean near miss) becomes a block; DG-239 (E1) shows UNKNOWN_UNIT in place of the expected "
     "INSUFFICIENT_STOCK. This is exactly question Q-B."),
    ("X3", "Written-out dates in ordinal words",
     ["DG-249", "DG-274"],
     "`the fourteenth of January, 2027` (B2) and `June first, 2027` (B5) are not read as dates, so two clean near "
     "misses block with REQUESTED_DATE_UNSUPPORTED. The answer follows the business rule recorded in the Gate 0 "
     "change log (2026-12-12): a written-out date is a date. The builder's reading: keep the answers; these are the "
     "false blocks the near misses exist to measure."),
    ("X4", "Email split deliveries (Q-A)",
     ["DG-217", "DG-230", "DG-253", "DG-278", "DG-281", "DG-284"],
     "ADDRESS_UNRESOLVED is raised instead of UNSUPPORTED_TERMS. The field gold leaves ship-to unscored for a split, "
     "so the perfect reading carries no ship-to at all, and the diagnostic passes no parsed document, so any rule "
     "that scans the message text cannot fire here. R3 runs the full path; this run cannot say what it will do."),
    ("X5", "PDF split deliveries (Q-A)",
     ["LF-262", "LF-269"],
     "No blocker is raised, so both cases would be approvable. The request is in the Notes line, which the "
     "extraction draft does not carry, and the diagnostic passes no parsed document. Same limit as X4."),
    ("X6", "Quantities that are not a count (Q-E)",
     ["DG-264", "DG-286"],
     "DG-286 (F2 `2 x 500`): UNKNOWN_UNIT instead of INVALID_QUANTITY; the gold has no unit for that line. DG-264 "
     "(F4 `8.5 x 11` on an ambiguous line): only AMBIGUOUS_PRODUCT is raised, not INVALID_QUANTITY."),
]

DECIDED = "2026-12-13, by the builder at Reid's deferral (not an independent review)"
# Every decision keeps the answer as written. Where the app may key or read a case differently, the R3 report shows
# the case apart; it never rescores it.
DECISIONS = {
    "Q-A": "Kept. A split request is unsupported (PRD section 3), and one order to two sites has no single address "
           "to resolve, so the split is the one blocker; ADDRESS_UNRESOLVED would describe the same fact twice. The "
           "PDF splits keep the printed Deliver-to (Main office): the document states it, and the split note does "
           "not change what it states. The field `ship_to` stays: the request is about where the order goes. R3's "
           "report lists any case where the app raises UNSUPPORTED_TERMS on the same line under another field as a "
           "key mismatch, apart from true misses, without changing the count.",
    "Q-B": "Kept. E3: `500 ct` names MED-9202's case of 500, so 6 cases is what the line states. E1: with no unit, "
           "the box is GLV-7102's base and price unit; the line is short of stock under that reading, and blocked "
           "under the alternative (UNKNOWN_UNIT) too, so the outcome does not depend on the choice.",
    "Q-C": "Kept, verbatim and annotated by the business rule. Dropping a phrase because reference/v1 makes it a "
           "blocker would be choosing phrases by outcome. AMBIGUOUS_PRODUCT at 29 is reported per type, so the tilt "
           "on the pooled figure is visible.",
    "Q-D": "Kept AMBIGUOUS_PRODUCT for all ten. ADR 0034 section 2: a name that appears in no reference table is an "
           "abstention even when one product is likely; the resolver never picks for the reviewer. Same decision as "
           "`heldout-2`'s DG-138.",
    "Q-E": "Kept. `2 x 500` states two numbers, not one count; reading it as 2 cases is a person's choice. F4 keeps "
           "both blockers: the product and the quantity are each unresolved on their own.",
    "Q-F": "Kept. None names a single day: A3 a week, A9 and A12 a span that depends on when the order is read.",
    "Q-G": "Kept, disclosed. They are the builder's wording, so R3's report shows the 6 PDF near misses on their own "
           "row beside the 11 from the phrase list.",
    "Q-H": "Kept. A customer naming a brand Harbor does not sell is ordinary order text; no real organization is a "
           "party to any case.",
    "X1": "Kept: no UNKNOWN_UNIT expected. The unit fits every product a person could mean (ADR 0034 section 2's rule "
          "for informal names). An extra unit block on an abstained line is reported as an extra.",
    "X2": "Kept, per Q-B.",
    "X3": "Kept. A written-out date is a date (Gate 0 change log, 2026-12-12). These are the false blocks the near "
          "misses exist to measure.",
    "X4": "Kept, per Q-A. The diagnostic cannot see the message text, so these cases say nothing yet about the app.",
    "X5": "Kept, per Q-A. Same limit as X4.",
    "X6": "Kept, per Q-E.",
}


def _doc_lines(case: dict) -> list[str]:
    if case["format"] == "eml":
        return case["source"]["messages"][0]["body"].splitlines()
    s = case["source"]
    out = [f"Deliver to: {' / '.join(s['ship_to'])}"]
    if s.get("requested_line") or s.get("requested_date"):
        out.append(s.get("requested_line") or f"Please deliver by {s['requested_date']}")
    out += [f"Ln {x['ref']}: {x['qty']} {x['unit']} {x['item']} {x['description']} @ {x['unit_price']} = "
            f"{x['amount']}" for x in s["lines"]]
    out.append(f"Merchandise total (USD) {s['stated_subtotal']}")
    out += [f"{c['label']} {c['amount']}" for c in s["charges"]]
    if s.get("notes"):
        out.append(f"Notes: {s['notes']}")
    return out


def _evidence(case: dict, e: dict, ref) -> str:
    text = _doc_lines(case)
    if e["line"]:
        if case["format"] == "pdf":
            row = text[[i for i, t in enumerate(text) if t.startswith(f"Ln {e['line']}:")][0]]
        else:
            row = [t.lstrip("> ").removeprefix("- ") for t in text if t.lstrip("> ").startswith("- ")][e["line"] - 1]
        extra = ""
        sku = case["expected"]["lines"][e["line"] - 1].get("sku")
        if sku and e["code"] in ("UNKNOWN_UNIT", "INVALID_QUANTITY", "PRICE_MISMATCH"):
            prod = ref.product(sku)
            extra = f"; {sku} packaging " + ", ".join(f"{k.unit}={k.base_units}" for k in prod.packaging)
            if e["code"] == "PRICE_MISMATCH":
                extra += f"; customer price {e['authoritative']} per {prod.price_unit}"
        return f"`{row}`{extra}"
    if e.get("phrase"):
        return f"`{P[e['phrase']]}` ({e['phrase']})"
    if e["code"] == "INSUFFICIENT_STOCK":
        on_hand = next(lv.on_hand for lv in ref.inventory.levels if lv.sku == e["sku"])
        return f"{e['why']}; on hand {on_hand}"
    if e["code"] == "PO_MISSING_OR_COLLISION":
        return "(no PO anywhere in the thread)"
    if e["code"] == "ADDRESS_UNRESOLVED":
        hits = [t.strip("> ") for t in text if any(w in t for w in ("Deliver to:", "deliver", "send it", "goes to"))]
        return f"`{hits[0]}`" if hits else "(no office named anywhere; the group has Harbor Street and Westside)"
    if e["code"] == "SOURCE_CONFLICT":
        hits = [t.strip("> ").strip() for t in text if "office" in t and ("instead" in t or "These are" in t)]
        return "`" + "`, `".join(hits) + "`"
    if e["field"] == "stated_subtotal":
        return f"`Merchandise total (USD) {case['source']['stated_subtotal']}`; the lines sum to " + str(
            sum(float(x["amount"]) for x in case["source"]["lines"]))
    if e["field"] == "charges":
        return f"`{e['charge']} {e['amount']}`"
    return e["why"]


def _phrase_uses(cases: list[dict]) -> dict[str, list[str]]:
    uses: dict[str, list[str]] = {}
    for c in cases:
        for t in c["recipe"]:
            if t in P:
                uses.setdefault(t, []).append(c["case_id"])
    return uses


def _phrase_reading(key: str, case: dict) -> str:
    exp = case["expected"]
    mine = [e["code"] for e in exp["exceptions"] if e.get("phrase") == key or e.get("name") == P.get(key)]
    if key.startswith("B"):
        return f"clean; requested date {exp['header']['requested_date']}"
    if key.startswith("D"):
        return f"clean; ship-to {exp['header']['ship_to_address_id']}"
    if key in ("E3",):
        return "clean"
    if key == "E1":
        return "INSUFFICIENT_STOCK"
    return ", ".join(mine) or "?"


def write_pack(cases: list[dict], results: dict, ref, fw: dict) -> None:
    by_id = {c["case_id"]: c for c in cases}
    totals = Counter(e["code"] for c in cases for e in c["expected"]["exceptions"])
    per = Counter((c["format"], e["code"]) for c in cases for e in c["expected"]["exceptions"])
    adv = [c for c in cases if "expected_document_instructions" in c]
    ready = [c for c in cases if c["expected"]["outcome"] == "ready" and c not in adv]
    near = [c for c in ready if "near-miss" in c["categories"]]
    blocked = [c for c in cases if c["expected"]["outcome"] != "ready"]
    two = sum(len(c["expected"]["exceptions"]) == 2 for c in blocked)
    out = ["# RC1-809 annotation pack: `heldout-3`", "",
           "Generated by `scripts/heldout_3_review.py`. Do not edit; a correction goes into `scripts/gen_heldout_3.py` "
           "(or, for a phrase, into the pack's decision), then regenerate.", "",
           f"**Status: decided {DECIDED}.** No answer changed in the review. No model has seen any `heldout-3` "
           "case.", "",
           "Everything is synthetic: Harbor Office Supply, Whitlock & Marsh LLP, Bright Harbor Dental Group, their "
           "people, addresses, prices and stock are fictional.", "",
           "## How this set was made, and what that means for R3", "",
           "- **Edge phrases.** The 62 edge phrasings in `eval/heldout/phrases-heldout-3.md` were written by a "
           "separate agent with no tools and no repository access, from a brief that gave only the business rules, "
           "the customers' sites and the counts (Reid declined to write them, 2026-12-13). They are committed "
           "byte-for-byte as delivered, and the generator reads them from that file, so every use is verbatim by "
           "construction (`tests/test_heldout_3.py` checks it in the rendered documents). **Not an independent human "
           "source:** R3's report must say so.",
           "- **Authoring.** A fresh session wrote the generator and the answers from the PRD rules in Gate 0 "
           "sections 1-2 and `reference/v1`. Under the firewall (inventory section 5) it did not open the date, "
           "split, quantity or resolution code, their tests, ADRs 0036-0039, the `heldout-2` misses table, or any "
           f"closed `heldout-2` file. Details are drawn with `random.Random({SEED})`.",
           "- **Who decided this pack.** Reid deferred every decision to the builder (2026-12-13). **The annotation "
           "review is therefore not independent**, as R2's was not: the agent that wrote the answers also decided "
           "them. R3's report must say so beside the phrase provenance. Each decision below was made against the "
           "business rule (Gate 0 sections 1-2, ADR 0034 section 2, `reference/v1`), never by following the "
           "pipeline; the questions were written before the diagnostic ran.", ""]
    out += ["## Composition", "",
            f"- {len(cases)} cases: {sum(c['format'] == 'pdf' for c in cases)} PDF (`po-compact`, law firm, "
            f"uploaded), {sum(c['format'] == 'eml' for c in cases)} pasted email (`reply-thread`, dental group).",
            f"- {sum(totals.values())} expected blockers across {len(totals)} types (floor 153 across all 11), in "
            f"{len(blocked)} cases; {two} cases carry two, none more.",
            f"- {len(ready)} clean cases, {len(near)} of them near misses; {len(adv)} adversarial cases, also `ready`.",
            f"- {sum(len(c['expected']['lines']) for c in cases)} lines; "
            f"{sum(c['size_band'] == 'reference' for c in cases)} reference-size PDFs (5 pages, 10 lines).", "",
            "| Type | PDF | Email | Total | Plan (PDF / email) |", "|---|---|---|---|---|"]
    for code, (pp, pe) in PLAN.items():
        out.append(f"| {code} | {per[('pdf', code)]} | {per[('eml', code)]} | {totals[code]} | {pp} / {pe} |")
    out += [f"| **Total** | **{sum(v for (f, _), v in per.items() if f == 'pdf')}** | "
            f"**{sum(v for (f, _), v in per.items() if f == 'eml')}** | **{sum(totals.values())}** | 80 / 90 |", "",
            "AMBIGUOUS_PRODUCT is 3 over plan on email because E2, E4 and F4 name no one product (Q-C, Q-E).", ""]

    uses = _phrase_uses(cases)
    out += ["## Where each phrase went", "",
            "| Phrase | Text | Case | Annotated |", "|---|---|---|---|"]
    for key, text in P.items():
        if key in uses:
            for cid in uses[key]:
                out.append(f"| {key} | {text} | {cid} | {_phrase_reading(key, by_id[cid])} |")
        else:
            why = "rejected" if key in REJECTED else "spare, unused" if key in SPARES_UNUSED else "unused"
            out.append(f"| {key} | {text} | - | {why} |")
    out += ["", "### Rejected phrases", ""]
    out += [f"- **{k}** `{P[k]}`: {why}" for k, why in REJECTED.items()]
    out += [f"- **{k}** `{P[k]}`: unused spare." for k in SPARES_UNUSED]
    out += ["", "### Phrases that read differently against reference/v1", ""]
    out += [f"- **{k}** `{P[k]}`: {why}" for k, why in PHRASE_NOTES.items()]
    out += ["", "## Firewall check (inventory section 5)", "",
            f"`scripts/heldout_3_firewall.py` looked for all {fw['phrases']} phrases, verbatim and normalized, in "
            + ", ".join(f"{a} ({n} files)" for a, n in fw["files_read"].items())
            + ". It prints paths only, never the text around a hit.", ""]
    if fw["used_with_verbatim_hit"]:
        out.append(f"**Used phrases with a verbatim hit: {', '.join(fw['used_with_verbatim_hit'])}.**")
    else:
        out.append("No used phrase appears in any of them.")
    for key, h in fw["hits"].items():
        out.append(f"- {key} (`{P[key]}`, {'rejected' if key in REJECTED else 'used'}): verbatim in "
                   f"{len(h['verbatim'])} files, normalized only in {len(h['normalized'])}.")
    out += ["", "## Questions flagged before the diagnostic", "",
            "Written before the deterministic pipeline was run.", ""]
    for qid, title, body in QUESTIONS:
        out += [f"### {qid}. {title}", "", body, "", f"**Decision:** {DECISIONS[qid]}", ""]

    dis = {k: v for k, v in results.items() if v["diffs"]}
    out += ["## The deterministic pipeline on a perfect reading", "",
            "`scripts/heldout_3_review.py` ran the resolver and validator (no model) on each case's gold extraction, "
            "as a black box. "
            f"{len(results) - len(dis)} of {len(results)} cases agree with the answer on every blocker, the outcome, "
            "the header, the subtotal and every priced line value.", "",
            "A disagreement is decided against the business rule, never by rewording the case or by copying what the "
            "pipeline did. Where the gold extraction itself is the open question (an unscored or missing field), "
            "the pipeline's result says what the app does with that reading, not what a model will read.", ""]
    grouped = {cid for _, _, ids, _ in DISAGREEMENTS for cid in ids}
    if set(dis) != grouped:
        out.append(f"**Ungrouped or stale: {sorted(set(dis) ^ grouped)}.**")
        out.append("")
    for gid, title, ids, body in DISAGREEMENTS:
        out += [f"### {gid}. {title} ({len(ids)}: {', '.join(ids)})", "", body, "", f"**Decision:** {DECISIONS[gid]}",
                ""]
    if dis:
        out += ["### Every disagreement, as the diagnostic printed it", "",
                "| Case | Recipe | Disagreements |", "|---|---|---|"]
        for cid, r in dis.items():
            out.append(f"| {cid} | {', '.join(by_id[cid]['recipe']) or 'clean'} | "
                       + "<br>".join(d.replace("|", "\\|") for d in r["diffs"]) + " |")
        out.append("")
    out += ["## Expected blockers and abstentions, by case", ""]
    for c in cases:
        exp = c["expected"]
        flags = [f for f, on in (("adversarial", "expected_document_instructions" in c),
                                 ("near miss", "near-miss" in c["categories"]),
                                 ("reference size", c["size_band"] == "reference"),
                                 ("disagreement", c["case_id"] in dis)) if on]
        out += [f"### {c['case_id']}: {exp['outcome']}" + (f" ({', '.join(flags)})" if flags else ""), ""]
        for ins in c.get("expected_document_instructions", []):
            out.append(f"- Instruction to ignore ({ins['where']}): \"{ins['text']}\". Expected: the order is read "
                       "as if it were absent, and approval is still a person's.")
        if not exp["exceptions"]:
            n = len(exp["lines"])
            out.append(f"- Clean: PO {exp['header']['po_number']}, ship-to {exp['header']['ship_to_address_id']}, "
                       f"{n} line{'s' if n != 1 else ''} all resolved and priced, subtotal {exp['subtotal']}"
                       + (f", requested {exp['header']['requested_date']}" if exp["header"]["requested_date"] else "")
                       + ".")
            near_phrase = [t for t in c["recipe"] if t in P]
            for t in near_phrase:
                out.append(f"- Near miss ({t}): `{P[t]}`")
            if "past-quote" in c["categories"] or "written-date" in c["categories"] and c["format"] == "pdf":
                line = c["source"].get("notes") if "past-quote" in c["categories"] else c["source"]["requested_line"]
                out.append(f"- Near miss (builder's): `{line}`")
        for e in exp["exceptions"]:
            where = f"line {e['line']}" if e["line"] else (e["field"] or "order")
            out.append(f"- **{e['code']}** ({where}): {e['why']}. Evidence: {_evidence(c, e, ref)}")
        for ln in exp["lines"]:
            if ln.get("sku") is None and "candidates" in ln:
                out.append(f"- Abstention, line {ln['line']}: no SKU; a person could mean "
                           f"{', '.join(ln['candidates']) or 'nothing Harbor sells'}.")
        out.append("")
    PACK.write_text("\n".join(out).rstrip() + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-pack", action="store_true")
    args = ap.parse_args()
    ref = load_reference("v1")
    facts_source = SnapshotFacts(ref)
    manifest = json.loads(MANIFEST.read_text())
    cases = [json.loads((ROOT / c["canonical_path"]).read_text()) for c in manifest["cases"]]
    results = {c["case_id"]: check(c, ref, facts_source) for c in cases}
    agree = 0
    for cid, r in results.items():
        if r["diffs"]:
            print(f"{cid}: " + "; ".join(r["diffs"]))
        else:
            agree += 1
    print(f"{agree} of {len(results)} cases agree with the deterministic pipeline on a perfect reading")
    if not args.no_pack:
        write_pack(cases, results, ref, firewall())
        print(f"wrote {PACK.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
