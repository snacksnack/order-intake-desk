"""Measure commercial validation against the canonical answers (RC1-744). No model calls, no spend.

Replays the frozen RC1-742 spike extractions (Haiku 5.5, effort medium) through harbor.resolution and then
harbor.validation, with the reference snapshot as the facts and the clock pinned to the snapshot's as_of, and scores
each case against eval/canonical:

- per line, where the SKU is right: authoritative unit price, price unit, line amount and price source
- per case: subtotal, ship-to address, requested date, the exceptions validation owns, and the outcome
  (approvable <-> canonical "ready")

    uv run python scripts/measure_validation.py            # summary
    uv run python scripts/measure_validation.py --cases    # one row per replayed run
    uv run python scripts/measure_validation.py --json out.json

Outcome is scored only where every expected exception is one this pipeline owns today; the rest are listed as
out of scope with the code that puts them there.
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
from scripts.measure_resolution import EFFORT, MODEL, RUNS, senders  # noqa: E402

# Exception codes resolution + validation raise. Anything else in a canonical answer belongs to a later story.
OWNED = {"CUSTOMER_UNRESOLVED", "AMBIGUOUS_PRODUCT", "UNKNOWN_UNIT", "INVALID_QUANTITY", "PO_MISSING_OR_COLLISION",
         "PRICE_MISMATCH", "TOTAL_MISMATCH", "UNSUPPORTED_TERMS", "ADDRESS_UNRESOLVED", "INSUFFICIENT_STOCK",
         "SOURCE_CONFLICT", "VALIDATION_STALE", "REQUESTED_DATE_UNSUPPORTED"}
LINE_FIELDS = ("unit_price", "price_unit", "line_amount", "price_source")


def measure() -> dict:
    ref = load_reference("v1")
    facts_source = SnapshotFacts(ref)
    runs = [json.loads(x) for x in RUNS.read_text().splitlines() if x.strip()]
    runs = [r for r in runs if r["model"] == MODEL and r["effort"] == EFFORT and r.get("extraction")]
    lines, header, outcome, exc, rows = Counter(), Counter(), Counter(), Counter(), []
    for run in runs:
        canon = json.loads((ROOT / "eval" / "canonical" / f"{run['case']}.json").read_text())
        exp = canon["expected"]
        if exp is None or exp.get("outcome") == "rejected_input":
            continue
        resolution = resolve(ref, run["extraction"], senders(canon))
        payload = {"draft": run["extraction"], "resolution": resolution.to_json()}
        skus = [ln.sku for ln in resolution.lines if ln.sku]
        facts = facts_source.fetch(resolution.customer.customer_id, skus)
        report = validate(ref, payload, facts, facts.observed_at)
        order = report.order
        misses = []

        for got, want in zip(order["lines"], exp["lines"], strict=False):
            if not want.get("sku") or got["sku"] != want["sku"]:
                continue
            for name in LINE_FIELDS:
                ok = got[name] == want.get(name)
                lines["correct" if ok else "wrong"] += 1
                if not ok:
                    misses.append(f"line {got['line']} {name}: {got[name]!r} != {want.get(name)!r}")
        for name, got in (("subtotal", order["subtotal"]),
                          ("ship_to_address_id", order["ship_to_address_id"]),
                          ("requested_date", order["requested_date"])):
            want = exp["subtotal"] if name == "subtotal" else exp["header"][name]
            ok = got == want
            header["correct" if ok else "wrong"] += 1
            if not ok:
                misses.append(f"{name}: {got!r} != {want!r}")

        want_exc = Counter((e["code"], e.get("line"), e.get("field")) for e in exp["exceptions"] if e["code"] in OWNED)
        got_exc = Counter((e["code"], e["line"], e["field"]) for e in report.exceptions if e["severity"] == "blocking")
        exc["expected"] += sum(want_exc.values())
        exc["found"] += sum((want_exc & got_exc).values())
        exc["extra"] += sum((got_exc - want_exc).values())
        misses += [f"missing exception {k}" for k in want_exc - got_exc]
        misses += [f"extra exception {k}" for k in got_exc - want_exc]

        foreign = sorted({e["code"] for e in exp["exceptions"]} - OWNED)
        if foreign:
            verdict = "out_of_scope"
        else:
            verdict = "correct" if report.approvable == (exp["outcome"] == "ready") else "WRONG"
            if verdict == "WRONG":
                misses.append(f"approvable={report.approvable} but canonical outcome is {exp['outcome']}")
        outcome[verdict] += 1
        rows.append({"case": run["case"], "repeat": run.get("repeat"), "approvable": report.approvable,
                     "expected_outcome": exp["outcome"], "verdict": verdict, "foreign": foreign,
                     "exceptions": [(e["code"], e["line"], e["field"]) for e in report.exceptions], "misses": misses})
    return {"runs": len(rows), "lines": dict(lines), "header": dict(header), "exceptions": dict(exc),
            "outcome": dict(outcome), "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", action="store_true", help="print one row per replayed run")
    parser.add_argument("--json", type=Path, help="write the full result as JSON")
    args = parser.parse_args()
    out = measure()
    print(f"runs {out['runs']}  lines {out['lines']}  header {out['header']}")
    print(f"exceptions {out['exceptions']}  outcome {out['outcome']}")
    for row in out["rows"]:
        if args.cases or row["misses"]:
            print(f"  {row['case']} r{row['repeat']} {row['verdict']:<12} approvable={row['approvable']!s:<5} "
                  f"{row['exceptions']} {'; '.join(row['misses'])}")
    if args.json:
        args.json.write_text(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
