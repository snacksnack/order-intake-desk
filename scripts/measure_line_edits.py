"""Measure line edits (RC1-763, ADR 0027) on the frozen dev extractions. No model calls, no spend, no database.

No frozen run drops or invents a line (RC1-744: 372/372 line values), so the damage is synthetic. Each of the 36 runs
is damaged once per line, in two ways, and repaired with a line edit:

- **dropped**: the line is taken out of the extraction (later lines take lower IDs, as they would if extraction had
  never read it). Validation is run, then a transcription `add_line` restates it from its own extraction quotes.
- **duplicated**: a copy of the line, citing the same segments, is inserted after it. Validation is run, then a
  transcription `remove_line` removes the copy with the reviewer's finding `duplicate`.

A dropped line is split by whether the document states a subtotal: without one, nothing in the document can show
that a line is missing, so only a reviewer reading the original finds it.

Per variant it records whether validation noticed the damage (a new blocker, or an approvable case that no longer is)
and whether the repaired report equals the undamaged one in *business values*: per order line the SKU, quantities,
units, authoritative price, price source and amount (as a multiset: IDs differ by design), the subtotal, ship-to and
outcome, and the blocking exceptions and warnings by code, rule and field. IDs, evidence and attribution are checked
separately: the added line takes an ID no line of the damaged case ever had.

    uv run python scripts/measure_line_edits.py
    uv run python scripts/measure_line_edits.py --json out.json
"""

import argparse
import copy
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.corrections import ADD_FIELDS, apply_batch, order_batch, parse_batch  # noqa: E402
from harbor.draft_views import known_ids  # noqa: E402
from harbor.reference import load_reference  # noqa: E402
from harbor.revisions import build  # noqa: E402
from harbor.validation import SnapshotFacts, validate  # noqa: E402
from scripts.measure_resolution import EFFORT, MODEL, RUNS, senders  # noqa: E402

ART = "0" * 64        # the measurement checks no parse: evidence verification is tested against Postgres and S3
ORDER_KEYS = ("sku", "order_qty", "order_unit", "base_qty", "base_unit", "unit_price", "price_unit", "price_source",
              "line_amount")


def report_of(ref, payload):
    res = payload["resolution"]
    facts = SnapshotFacts(ref).fetch(res["customer"]["customer_id"], [ln["sku"] for ln in res["lines"] if ln["sku"]])
    return validate(ref, payload, facts, facts.observed_at)


def business(report) -> dict:
    """What an order and its validation mean, without line IDs, evidence or attribution."""
    order = report.order
    return {"lines": sorted(json.dumps([ol[k] for k in ORDER_KEYS]) for ol in order["lines"]),
            "subtotal": order["subtotal"], "ship_to": order["ship_to_address_id"], "approvable": report.approvable,
            "blocking": sorted((e["code"], e["rule"], e["field"] or "") for e in report.exceptions
                               if e["severity"] == "blocking"),
            "warnings": sorted((w["rule"], w["field"] or "") for w in report.warnings)}


def noticed(before, after) -> bool:
    """Did validation notice the damage: a blocker the undamaged case lacks, or lost approvability?"""
    return (before.approvable and not after.approvable) or bool(
        Counter(business(after)["blocking"]) - Counter(business(before)["blocking"]))


def _quotes(line: dict) -> list[dict]:
    out, seen = [], set()
    for name in ("line_ref", *ADD_FIELDS):
        for ev in (line.get(name) or {}).get("evidence", []):
            key = (ev["segment"], ev["quote"])
            if key not in seen:
                seen.add(key)
                out.append({"artifact": ART, "segment": ev["segment"], "quote": ev["quote"]})
    return out


def _edit(ref, payload, raw):
    items = order_batch(parse_batch(raw, line_edits=True))
    ch = apply_batch(payload, items, revision=2, actor="measure", accepted_prices={})
    built = build(ref, payload["draft"], payload["sender_addresses"], ch.selections, ch.corrections,
                  ch.acceptances, ch.line_edits)
    return built.payload, ch


def measure() -> dict:
    ref = load_reference("v1")
    runs = [json.loads(x) for x in RUNS.read_text().splitlines() if x.strip()]
    runs = [r for r in runs if r["model"] == MODEL and r["effort"] == EFFORT and r.get("extraction")]
    out = {"runs": 0, "lines": 0, "dropped": Counter(), "duplicated": Counter(), "ids": Counter(), "misses": []}
    for run in runs:
        canon = json.loads((ROOT / "eval" / "canonical" / f"{run['case']}.json").read_text())
        if canon["expected"] is None or canon["expected"].get("outcome") == "rejected_input":
            continue
        out["runs"] += 1
        sent = senders(canon)
        base = report_of(ref, build(ref, run["extraction"], sent, []).payload)
        lines = run["extraction"]["lines"]
        for k, line in enumerate(lines):
            out["lines"] += 1
            tag = f"{run['case']}/{run.get('run', '')} line {k + 1}"

            # dropped, then restored by a transcription add quoting the line's own extraction evidence
            damaged = copy.deepcopy(run["extraction"])
            del damaged["lines"][k]
            d_payload = build(ref, damaged, sent, []).payload
            d = out["dropped"]
            stated = (run["extraction"]["header"].get("stated_subtotal") or {}).get("status") == "present"
            d[f"{'noticed' if noticed(base, report_of(ref, d_payload)) else 'unnoticed'}_"
              f"{'with' if stated else 'without'}_subtotal"] += 1
            values = {n: line[n]["value"] for n in ADD_FIELDS
                      if (line.get(n) or {}).get("status") == "present" and line[n].get("value")}
            if not {"item_code", "description"} & set(values) or "quantity" not in values:
                d["not_restatable"] += 1
                out["misses"].append(f"{tag}: dropped line states no item or quantity to restate")
                continue
            fixed, ch = _edit(ref, d_payload, [{"kind": "add_line", "basis": "transcription", "fields": values,
                                                "reason": "the document states this line", "evidence": _quotes(line)}])
            new_id = ch.added[0]["line"]
            out["ids"]["fresh" if new_id not in known_ids(d_payload) else "reused"] += 1
            same = business(report_of(ref, fixed)) == business(base)
            d["restored" if same else "differs"] += 1
            if not same:
                out["misses"].append(f"{tag}: restored order differs from the undamaged one")

            # duplicated, then the copy removed by transcription with the reviewer's finding
            damaged = copy.deepcopy(run["extraction"])
            damaged["lines"].insert(k + 1, copy.deepcopy(line))
            u_payload = build(ref, damaged, sent, []).payload
            u = out["duplicated"]
            u["noticed" if noticed(base, report_of(ref, u_payload)) else "unnoticed"] += 1
            quotes = _quotes(line) or [{"note": "no extraction quote"}]
            if "quote" not in quotes[0]:
                u["not_removable"] += 1
                out["misses"].append(f"{tag}: the duplicate cites no quote to examine")
                continue
            fixed, ch = _edit(ref, u_payload, [{"kind": "remove_line", "basis": "transcription", "line": k + 2,
                                                "finding": {"kind": "duplicate", "duplicate_of": k + 1},
                                                "reason": "the row was read twice", "evidence": quotes}])
            diag = ch.line_edits[-1]["diagnostics"]
            u["flagged_shared" if k + 1 in diag["shares_segments_with"] else "not_flagged"] += 1
            same = business(report_of(ref, fixed)) == business(base)
            u["restored" if same else "differs"] += 1
            if not same:
                out["misses"].append(f"{tag}: order after removing the duplicate differs from the undamaged one")
    return {k: dict(v) if isinstance(v, Counter) else v for k, v in out.items()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    result = measure()
    print(json.dumps({k: v for k, v in result.items() if k != "misses"}, indent=2))
    for m in result["misses"]:
        print("  -", m)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
