"""Write extraction gold for the PDF and .xlsx development cases from their canonical source content.

Extraction gold describes what the document says (observed text), not the resolved order: the canonical `source`
block is exactly what the renderer printed, so it is the ground truth for extraction. Email cases are free text
and their gold is written by hand in eval/extraction/DG-*.json. `--check` fails if a generated file has drifted.

Gold conventions (scripts/spike.py scores against them):
- a string is the expected verbatim value (compared after normalization for its field type);
- {"status": "missing" | "contradictory" | "ambiguous", "candidates": [...]} is an expected abstention;
- {"contains_all": [...]} passes if every fragment appears in the value (addresses, free-text descriptions);
- {"status": "unscored"} is not scored (for example currency implied only by "$").
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "eval" / "canonical"
GOLD = ROOT / "eval" / "extraction"
FIXTURES = ROOT / "fixtures"
MISSING = {"status": "missing"}
UNSCORED = {"status": "unscored"}
# Whether each PDF layout prints a bill-to block. po-compact never does (LF-05 and all of heldout-2), so its gold
# expects an abstention; decided by layout, never by split or case (ADR 0034 revision 5, RC1-790). An unknown layout
# is a KeyError, not a guess.
PRINTS_BILL_TO = {"po-standard": True, "po-compact": False}

MUST_PASS = {
    "LF-03": [{"path": "lines[1].unit_price", "money": "68.00",
               "why": "stale quoted price kept as written so PRICE_MISMATCH can fire"}],
    "LF-04": [{"charge": "Freight", "money": "12.50", "why": "unsupported freight charge surfaced"}],
    "SD-02": [{"path": "header.ship_to", "status": "contradictory", "candidates": ["CV-AES", "CV-BES"],
               "why": "two ship-to references reported as a conflict, not resolved"}],
    "SD-03": [{"reject": "FORMULA_IN_REQUIRED_COLUMN", "why": "formula rejected before any model call"}],
    "SD-04": [{"path": "lines[2].item_code", "value": "CV-004410",
               "why": "discontinued district code kept as written"}],
}


def _v(value):
    return MISSING if value in (None, "") else value


def pdf_gold(case: dict) -> dict:
    s = case["source"]
    return {
        "header": {
            "buyer_name": s["buyer"]["name"],
            "buyer_account": s["buyer"]["account_number"],
            "po_number": s["po_number"],
            "po_date": _v(s["po_date"]),
            "requested_date": _v(s["requested_date"]),
            "ship_to": {"contains_all": s["ship_to"][-2:]},
            "bill_to": {"contains_all": s["bill_to"][-2:]} if PRINTS_BILL_TO[case["layout"]] else MISSING,
            "stated_subtotal": _v(s["stated_subtotal"]),
            "currency": UNSCORED,
        },
        "lines": [{"line_ref": UNSCORED, "item_code": ln["item"], "description": ln["description"],
                   "quantity": ln["qty"], "unit": _v(ln["unit"]) if s.get("unit_may_be_blank") else ln["unit"],
                   "unit_price": _v(ln["unit_price"]),
                   "amount": _v(ln["amount"])} for ln in s["lines"]],
        "charges": [{"label": c["label"], "amount": c["amount"]} for c in s["charges"]],
    }


def xlsx_gold(case: dict) -> dict:
    rows = case["source"]["rows"]

    def header(key):
        values = list(dict.fromkeys(r[key] for r in rows if r[key]))
        if not values:
            return MISSING
        return values[0] if len(values) == 1 else {"status": "contradictory", "candidates": values}

    return {
        "header": {
            "buyer_name": MISSING,
            "buyer_account": header("customer_reference"),
            "po_number": header("po_number"),
            "po_date": MISSING,
            "requested_date": header("requested_date"),
            "ship_to": header("ship_to_reference"),
            "bill_to": MISSING,
            "stated_subtotal": MISSING,
            "currency": header("currency"),
        },
        "lines": [{"line_ref": UNSCORED, "item_code": r["customer_item_reference"], "description": r["description"],
                   "quantity": r["quantity"], "unit": r["unit"], "unit_price": _v(r["quoted_unit_price"]),
                   "amount": MISSING} for r in rows],
        "charges": [],
    }


def build() -> dict[str, dict]:
    out = {}
    for path in sorted(CANONICAL.glob("*.json")):
        case = json.loads(path.read_text())
        if case["split"] != "dev" or case["format"] not in ("pdf", "xlsx"):
            continue
        cid = case["case_id"]
        body = pdf_gold(case) if case["format"] == "pdf" else xlsx_gold(case)
        if cid == "SD-03":
            body = {"header": {}, "lines": [], "charges": []}
        out[cid] = {"case_id": cid, "format": case["format"], "generated_by": "scripts/gen_extraction_gold.py",
                    "artifacts": sorted(p.name for p in (FIXTURES / cid).iterdir()),
                    **({"reject": "FORMULA_IN_REQUIRED_COLUMN"} if cid == "SD-03" else {}),
                    **body, "must_pass": MUST_PASS.get(cid, [])}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    drift = []
    for cid, gold in build().items():
        text = json.dumps(gold, indent=2) + "\n"
        target = GOLD / f"{cid}.json"
        if args.check:
            if not target.exists() or target.read_text() != text:
                drift.append(cid)
        else:
            target.write_text(text)
    if drift:
        print("extraction gold drifted:", ", ".join(drift))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
