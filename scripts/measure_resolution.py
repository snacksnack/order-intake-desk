"""Measure deterministic resolution before writing any model ranking (RC1-743 decision 2, 2026-12-09).

Replays the frozen RC1-742 spike extractions (the accepted extractor: Haiku 5.5, effort medium) through
harbor.resolution and scores every line against the canonical answers. No model calls, no spend.

    uv run python scripts/measure_resolution.py            # summary table
    uv run python scripts/measure_resolution.py --lines    # every scored line
    uv run python scripts/measure_resolution.py --json out.json

A line the resolver leaves ambiguous although the canonical answer names a SKU is a line ranking could help
with. A line it resolves to the wrong SKU is a precision failure, which ranking cannot fix.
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

RUNS = ROOT / "eval" / "results" / "spike" / "runs.jsonl"
MODEL, EFFORT = "claude-haiku-5-5", "medium"
OWNED = {"CUSTOMER_UNRESOLVED", "AMBIGUOUS_PRODUCT", "UNKNOWN_UNIT", "INVALID_QUANTITY"}


def senders(canonical: dict) -> list[str]:
    return [m["from"] for m in canonical.get("source", {}).get("messages", []) if m.get("from")]


def score_line(res, gold: dict | None) -> str:
    if gold is None:
        return "extra_line"
    if gold.get("sku"):
        if res.sku == gold["sku"]:
            return "correct"
        if res.sku is not None:
            return "WRONG"
        ids = {c.id for c in res.candidates}
        return "ambiguous_gold_in_candidates" if gold["sku"] in ids else "ambiguous_gold_missing"
    # canonical answer: stays ambiguous
    if res.sku is not None:
        return "WRONG"
    want = set(gold.get("candidates", []))
    got = {c.id for c in res.candidates}
    return "held_ambiguous" if not want or want <= got else "held_ambiguous_candidates_differ"


def measure(no_sender: bool = False) -> dict:
    ref = load_reference("v1")
    runs = [json.loads(x) for x in RUNS.read_text().splitlines() if x.strip()]
    runs = [r for r in runs if r["model"] == MODEL and r["effort"] == EFFORT and r.get("extraction")]
    tally, codes, customer, rows = Counter(), Counter(), Counter(), []
    for run in runs:
        canon = json.loads((ROOT / "eval" / "canonical" / f"{run['case']}.json").read_text())
        exp = canon["expected"]
        if exp is None or exp.get("outcome") == "rejected_input":
            continue
        r = resolve(ref, run["extraction"], [] if no_sender else senders(canon))
        cust_ok = r.customer.customer_id == exp["header"]["customer_id"]
        customer["correct" if cust_ok else ("WRONG" if r.customer.customer_id else "unresolved")] += 1
        gold_lines = exp["lines"]
        for i, res in enumerate(r.lines):
            verdict = score_line(res, gold_lines[i] if i < len(gold_lines) else None)
            if not cust_ok and verdict == "correct":
                verdict = "correct_sku_customer_unresolved"
            tally[verdict] += 1
            rows.append({"case": run["case"], "repeat": run.get("repeat"), "line": res.line, "verdict": verdict,
                         "sku": res.sku, "candidates": [c.id for c in res.candidates],
                         "gold": gold_lines[i] if i < len(gold_lines) else None,
                         "reasons": [x.rule for x in res.reasons]})
        want = Counter((e["code"], e["line"]) for e in exp["exceptions"] if e["code"] in OWNED)
        got = Counter((e.code, e.line) for e in r.exceptions if e.code in OWNED)
        codes["expected"] += sum(want.values())
        codes["found"] += sum((want & got).values())
        codes["extra"] += sum((got - want).values())
        for key in got - want:
            codes[f"extra {key[0]}"] += 1
        for key in want - got:
            codes[f"missed {key[0]}"] += 1
    return {"extractions": len(runs), "customer": dict(customer), "lines": dict(tally), "exceptions": dict(codes),
            "rows": rows}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lines", action="store_true")
    ap.add_argument("--json", type=Path)
    ap.add_argument("--no-sender", action="store_true", help="drop sender addresses (today's PDF/paste intake)")
    args = ap.parse_args()
    out = measure(args.no_sender)
    print(f"{out['extractions']} frozen extractions ({MODEL}, {EFFORT}); sender addresses "
          f"{'dropped' if args.no_sender else 'from the canonical messages'}")
    print("customer:", out["customer"])
    print("lines:", out["lines"])
    print("owned exceptions:", out["exceptions"])
    if args.lines:
        for row in out["rows"]:
            if row["verdict"] != "correct":
                print(row)
    if args.json:
        args.json.write_text(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
