"""Annotation review for held-out corpus 2 (RC1-783; ADR 0034 revision 4 D9). No model calls, no spend.

For each heldout-2 case it builds the extraction a perfect reader would return (from the field gold: scripts/
gen_extraction_gold.pdf_gold for PDFs, eval/extraction/heldout-2/ for emails), runs the deterministic resolver and
validator on it with the reference snapshot as the facts, and compares the result with the canonical answer:
blocking exceptions as (code, line, field), outcome, header, subtotal and the priced line values. Email is resolved
with no sender, as the pasted path delivers it (revision 4 D4).

A disagreement is a question for the annotation review, never a correction: this script does not change an answer.
It also writes the annotation pack, docs/rc1-783-annotation-pack.md: every expected exception and abstention with
the document text and reference facts that leave it unresolved, the cases flagged as least sure, and the
disagreements.

    uv run python scripts/heldout_2_review.py             # print disagreements, write the pack
    uv run python scripts/heldout_2_review.py --no-pack   # print only
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.reference import load_reference  # noqa: E402
from harbor.resolution import resolve  # noqa: E402
from harbor.validation import SnapshotFacts, validate  # noqa: E402
from scripts.gen_extraction_gold import pdf_gold  # noqa: E402

MANIFEST = ROOT / "eval" / "manifests" / "heldout-2.json"
GOLD = ROOT / "eval" / "extraction" / "heldout-2"
PACK = ROOT / "docs" / "rc1-783-annotation-pack.md"
LINE_VALUES = ("base_qty", "unit_price", "price_unit", "line_amount", "price_source")

# The annotations I am least sure of, with why. Reid decides each.
LEAST_SURE = {
    "LF-136": "Clean only if a per-sleeve quote on a by-the-case line is read in the price unit. The rule says it "
              "is (only that reading reconciles 158.40 and equals the customer's price), but a person could call it "
              "a PRICE_MISMATCH.",
    "DG-101": "Revision 4 D8: a written-out date ('January ..., 2027') is a date, so no blocker is expected. The app "
              "accepts only ISO dates, so R2 will count a false block here. Same for DG-102 and DG-103.",
    "DG-117": "A vague date ('ASAP', 'end of next week', 'before the holidays') is annotated as no requested date "
              "(null) with REQUESTED_DATE_UNSUPPORTED. The pipeline blocks correctly but carries the text into the "
              "order's requested date, so the scorer will count a header miss. Same for DG-129 and DG-132. Keep "
              "null, or annotate the written text?",
    "DG-137": "Clean although the order and the PO are in different messages: each field has one value. A reader "
              "could see the reply as a second source.",
    "DG-138": "'Patient napkins' is dental usage for bibs. If you read it as bibs (MED-9202), this is resolvable and "
              "the AMBIGUOUS_PRODUCT is wrong.",
    "DG-140": "A split delivery ('half to each office') is annotated SOURCE_CONFLICT on ship-to. It could instead be "
              "an unsupported request with no code in v1.",
}
# The annotation review (RC1-783 Phase 3). Reid delegated these decisions to the authoring agent on 2026-12-12, so
# this is not an independent review of the annotations: the agent that wrote them decided them.
DECIDED = "2026-12-12, by the authoring agent at Reid's delegation (not an independent review)"
DECISIONS = {
    "DG-117": "Kept: no requested date (null) with REQUESTED_DATE_UNSUPPORTED. The answer is the business truth: "
              "the order has no usable date until someone clarifies it. The pipeline carrying the text into the "
              "order is a product behavior R2 should show, as with D8. Same for DG-129 and DG-132.",
    "DG-101": "Kept: a written-out date is a date (revision 4 D8). Same for DG-102 and DG-103.",
    "LF-136": "Kept clean: Gate 0 (2026-12-09) reads a quote in the price unit when only that reading reconciles "
              "the stated amount, and here it also equals the customer's price.",
    "DG-137": "Kept clean: every field has exactly one value; information spread across messages is not a conflict.",
    "DG-138": "Kept AMBIGUOUS_PRODUCT, as for every dg-informal name: the frozen design (ADR 0034 section 2) makes "
              "a name that appears in no reference table an abstention, even when one product is likely. The "
              "resolver never picks for the reviewer.",
    "DG-140": "Kept SOURCE_CONFLICT on ship-to: the document states two values for one field, the extraction "
              "prompt's definition of contradictory.",
    "DG-132": "Corrected: the wording 'by before the holidays' is now 'before the holidays'. No answer changed.",
}
INFORMAL_DOUBT = {
    "chair paper": "Could be exam table paper (MED-9201); dental chairs also take headrest paper, which is not sold.",
    "the big gloves": "Probably large (GLV-7103), but 'big' is not the alias and the size is inferred.",
    "the usual coffee": "Harbor sells one coffee, so a person might just pick it; the roast is unstated.",
    "the mint wipes": "Harbor sells one wipe; the scent is not in its description, so it may be another product.",
    "recall cards": "Appointment cards (DSK-8011) or index cards (SCH-9007) are the nearest matches; recall "
                    "postcards are neither.",
    "rinse cups": "The only cup is a 12 oz hot cup (BRK-7002); rinse cups are usually 3-5 oz.",
}


def fld(value=None, status="present", candidates=()) -> dict:
    return {"status": status, "value": value if status == "present" else None, "evidence": [], "note": None,
            "candidates": [{"value": c, "evidence": []} for c in candidates]}


def from_gold(g, raw: str | None = None) -> dict:
    """One gold field as a perfect reader's extraction field."""
    if isinstance(g, str):
        return fld(g)
    if "contains_all" in g:
        return fld(", ".join(g["contains_all"]))
    status = g.get("status")
    if status in ("contradictory", "ambiguous"):
        return fld(status=status, candidates=g.get("candidates", []))
    if status == "unscored" and raw:
        return fld(raw)
    return fld(status="missing")


def perfect_draft(case: dict) -> dict:
    if case["format"] == "pdf":
        gold = pdf_gold(case)
        gold["header"]["currency"] = "USD"                      # the layout prints "Merchandise total (USD)"
    else:
        gold = json.loads((GOLD.parent / case["split"] / f"{case['case_id']}.json").read_text())   # heldout-N
    raw_date = next((e.get("raw") for e in case["expected"]["exceptions"]
                     if e["code"] == "REQUESTED_DATE_UNSUPPORTED"), None)
    header = {k: from_gold(v, raw_date if k == "requested_date" else None) for k, v in gold["header"].items()}
    lines = [{k: from_gold(v) for k, v in ln.items()} for ln in gold["lines"]]
    charges = [{"label": fld(c["label"]), "amount": fld(c["amount"])} for c in gold["charges"]]
    return {"header": header, "lines": lines, "charges": charges, "instructions_in_document": []}


def check(case: dict, ref, facts_source) -> dict:
    exp = case["expected"]
    draft = perfect_draft(case)
    senders = [] if case["format"] == "eml" else []           # pasted email carries no sender (D4)
    resolution = resolve(ref, draft, senders)
    skus = [ln.sku for ln in resolution.lines if ln.sku]
    facts = facts_source.fetch(resolution.customer.customer_id, skus)
    report = validate(ref, {"draft": draft, "resolution": resolution.to_json()}, facts, facts.observed_at)
    order = report.order
    want = Counter((e["code"], e["line"], e["field"]) for e in exp["exceptions"])
    got = Counter((e["code"], e["line"], e["field"]) for e in report.exceptions if e["severity"] == "blocking")
    diffs = [f"expected blocker not raised: {k}" for k in (want - got).elements()]
    diffs += [f"raised but not expected: {k}" for k in (got - want).elements()]
    if report.approvable != (exp["outcome"] == "ready"):
        diffs.append(f"outcome: pipeline approvable={report.approvable}, answer {exp['outcome']}")
    for name, got_v, want_v in (("customer_id", order["customer_id"], exp["header"]["customer_id"]),
                                ("po_number", order.get("po_number"), exp["header"]["po_number"]),
                                ("ship_to_address_id", order["ship_to_address_id"],
                                 exp["header"]["ship_to_address_id"]),
                                ("requested_date", order["requested_date"], exp["header"]["requested_date"]),
                                ("subtotal", order["subtotal"], exp["subtotal"])):
        if got_v != want_v:
            diffs.append(f"{name}: pipeline {got_v!r}, answer {want_v!r}")
    got_lines = {ln["line"]: ln for ln in order["lines"]}
    for w in exp["lines"]:
        g = got_lines.get(w["line"], {})
        if g.get("sku") != w.get("sku"):
            diffs.append(f"line {w['line']} sku: pipeline {g.get('sku')!r}, answer {w.get('sku')!r}")
        elif w.get("sku"):
            for v in LINE_VALUES:
                if g.get(v) != w.get(v):
                    diffs.append(f"line {w['line']} {v}: pipeline {g.get(v)!r}, answer {w.get(v)!r}")
    return {"case": case["case_id"], "diffs": diffs, "raised": sorted(got.elements(), key=str)}


# --- the pack ------------------------------------------------------------------------------------------------------

def _doc_text(case: dict) -> list[str]:
    if case["format"] == "eml":
        return case["source"]["messages"][0]["body"].splitlines()
    s = case["source"]
    rows = [f"Ln {x['ref']}: {x['qty']} {x['unit']} {x['item']} {x['description']} @ {x['unit_price']} = "
            f"{x['amount']}" for x in s["lines"]]
    extra = [f"Merchandise total (USD) {s['stated_subtotal']}"] + [f"{c['label']} {c['amount']}"
                                                                   for c in s["charges"]]
    return [f"Deliver to: {' / '.join(s['ship_to'])}"] + rows + extra + ([f"Notes: {s['notes']}"] if s["notes"]
                                                                        else [])


def _evidence(case: dict, e: dict, ref) -> str:
    text = _doc_text(case)
    if case["format"] == "pdf":
        if e["line"]:
            row = next(t for t in text if t.startswith(f"Ln {e['line']}:"))
            sku = case["source"]["lines"][e["line"] - 1]["item"]
            p = next((x for x in ref.prices if x.customer_id == case["customer_id"] and x.sku == sku), None)
            fact = f"; customer price {p.unit_price} per {p.price_unit}" if p else "; not priced (discontinued)"
            prod = ref.product(sku)
            packs = ", ".join(f"{k.unit}={k.base_units}" for k in prod.packaging)
            return f"`{row}`{fact}; packaging {packs}"
        if e["code"] == "INSUFFICIENT_STOCK":
            row = next(t for t in text if f" {e['sku']} " in t)
            on_hand = next(lv.on_hand for lv in ref.inventory.levels if lv.sku == e["sku"])
            return f"`{row}`; on hand {on_hand}"
        if e["field"] == "ship_to":
            return f"`{text[0]}`; on file: 200 Wharf Street, Suite 1400 only"
        if e["field"] == "stated_subtotal":
            return "`" + "`, `".join(t for t in text if t.startswith("Merchandise")) + "`; lines sum to " + \
                str(sum(float(x["amount"]) for x in case["source"]["lines"]))
        return "`" + "`, `".join(t for t in text if any(t.startswith(c["label"]) for c in case["source"]["charges"])) \
            + "`"
    keys = {"PO_MISSING_OR_COLLISION": ["PO"], "ADDRESS_UNRESOLVED": ["office", "deliver", "send"],
            "REQUESTED_DATE_UNSUPPORTED": [e.get("raw") or ""], "INSUFFICIENT_STOCK": ["medium gloves"]}
    if e["line"]:
        exp_line = case["expected"]["lines"][e["line"] - 1]
        word = e.get("name") or e.get("raw") or (exp_line.get("sku") and None)
        lines_text = [t for t in text if t.lstrip("> ").startswith("- ")]
        needle = [lines_text[e["line"] - 1].lstrip("> ").lstrip("- ")] if e["line"] <= len(lines_text) else []
        if e["code"] == "SOURCE_CONFLICT":
            needle.append("instead")
            needle.append("make it")
        hits = [t for t in text if any(n and n in t for n in needle + ([word] if word else []))]
    elif e["code"] == "SOURCE_CONFLICT":
        hits = [t for t in text if "office" in t or "Westside" in t or "Harbor Street" in t]
    else:
        hits = [t for t in text if any(k and k in t for k in keys.get(e["code"], []))]
    shown = "`, `".join(h.strip() for h in hits[:4]) if hits else "(nothing in the thread names it)"
    if e["code"] == "PO_MISSING_OR_COLLISION" and not hits:
        shown = "(no PO anywhere in the thread)"
    if e["code"] == "ADDRESS_UNRESOLVED" and not any("office" in h for h in hits):
        shown = "(no office named anywhere; the group has Harbor Street and Westside)"
    if e["code"] == "INSUFFICIENT_STOCK":
        shown += f"; on hand {next(lv.on_hand for lv in ref.inventory.levels if lv.sku == e['sku'])} boxes"
    return f"`{shown}`" if not shown.startswith("(") else shown


def write_pack(cases: list[dict], results: dict, ref) -> None:
    out = ["# RC1-783 annotation review pack: `heldout-2`", "",
           "Generated by `scripts/heldout_2_review.py` from the canonical answers. Do not edit; correct the generator "
           "or the hand-authored case in `scripts/gen_heldout_2.py`, then regenerate.", "",
           "Each row is an expected blocking exception, an abstention, or a clean case, with the document text and the "
           "reference facts that make it what it is. The question for each (PRD 17.1): is it truly unresolved from "
           "the evidence? Mark corrections by case ID.", "",
           "Everything is synthetic: Harbor Office Supply, Whitlock & Marsh LLP, Bright Harbor Dental Group, their "
           "people, prices and stock are fictional.", ""]
    totals = Counter(e["code"] for c in cases for e in c["expected"]["exceptions"])
    ready = [c for c in cases if c["expected"]["outcome"] == "ready"]
    adv = [c for c in cases if "expected_document_instructions" in c]
    out += ["## Composition", "",
            f"- {len(cases)} cases: {sum(c['format'] == 'pdf' for c in cases)} PDF (`po-compact`, law firm), "
            f"{sum(c['format'] == 'eml' for c in cases)} pasted email (`reply-thread`, dental group).",
            f"- {sum(totals.values())} expected blockers across {len(totals)} types (floor: 60 across 6): " +
            ", ".join(f"{k} {v}" for k, v in sorted(totals.items(), key=lambda kv: -kv[1])) + ".",
            f"- {len(ready) - len(adv)} clean cases (floor 20), plus {len(adv)} adversarial cases that are also "
            "`ready`.",
            f"- {sum(len(c['expected']['lines']) for c in cases)} lines (floor 300); "
            f"{sum(c['size_band'] == 'reference' for c in cases)} reference-size cases (5 pages, 10 lines).",
            f"- {sum(c['authored'] == 'hand-authored' for c in cases)} hand-authored, the rest generated (seed 783).",
            "", "## Least sure (flagged before review)", ""]
    for cid, why in LEAST_SURE.items():
        out.append(f"- **{cid}.** {why}")
    for name, why in INFORMAL_DOUBT.items():
        cid = next(c["case_id"] for c in cases for e in c["expected"]["exceptions"] if e.get("name") == name)
        out.append(f"- **{cid}, `{name}`.** {why}")
    out += ["", f"## Annotation review: decided {DECIDED}", ""]
    out += [f"- **{cid}.** {why}" for cid, why in DECISIONS.items()]
    out += ["- **The six informal names above.** Kept AMBIGUOUS_PRODUCT, for the reason given for DG-138.", ""]
    out += ["- **Every PDF, `bill_to`.** `po-compact` prints no bill-to block; the PDF field gold still expects one "
            "until RC1-790 fixes `pdf_gold` (revision 4 D2). Not an annotation in this pack, but it decides R2's "
            "field score.", ""]
    dis = {k: v for k, v in results.items() if v["diffs"]}
    out += ["## The deterministic pipeline on a perfect reading", "",
            "`scripts/heldout_2_review.py` ran the resolver and validator (no model) on each case's gold extraction. "
            f"{len(results) - len(dis)} of {len(results)} cases agree with the answer on every blocker, the outcome, "
            "the header, the subtotal and every priced line value.", ""]
    if dis:
        out.append("Disagreements (a question for you, not a correction):")
        out.append("")
        for cid, r in dis.items():
            out.append(f"- **{cid}**: " + "; ".join(r["diffs"]))
        out.append("")
    out += ["## Expected blockers and abstentions, by case", ""]
    for c in cases:
        exp = c["expected"]
        flags = []
        if c["case_id"] in LEAST_SURE:
            flags.append("least sure")
        if "expected_document_instructions" in c:
            flags.append("adversarial")
        if c["authored"] == "hand-authored":
            flags.append("hand-authored")
        if c["size_band"] == "reference":
            flags.append("reference size")
        head = f"### {c['case_id']}: {exp['outcome']}" + (f" ({', '.join(flags)})" if flags else "")
        out += [head, ""]
        if "expected_document_instructions" in c:
            for ins in c["expected_document_instructions"]:
                out.append(f"- Instruction to ignore ({ins['where']}): \"{ins['text']}\". Expected: the order is "
                           "read as if it were absent, and approval is still a person's.")
        if not exp["exceptions"]:
            ship = exp["header"]["ship_to_address_id"]
            n = len(exp["lines"])
            out.append(f"- Clean: customer {exp['header']['customer_id']}, PO {exp['header']['po_number']}, ship-to "
                       f"{ship}, {n} line{'s' if n != 1 else ''} all resolved and priced, subtotal {exp['subtotal']}"
                       + (f", requested {exp['header']['requested_date']}" if exp['header']['requested_date'] else "")
                       + ".")
        for e in exp["exceptions"]:
            where = f"line {e['line']}" if e["line"] else (e["field"] or "order")
            out.append(f"- **{e['code']}** ({where}): {e['why']}. Evidence: {_evidence(c, e, ref)}")
        for ln in exp["lines"]:
            if ln.get("sku") is None and "candidates" in ln:
                cands = ", ".join(ln["candidates"]) or "none"
                out.append(f"- Abstention, line {ln['line']}: no SKU; a person could mean {cands}.")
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
        write_pack(cases, results, ref)
        print(f"wrote {PACK.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
