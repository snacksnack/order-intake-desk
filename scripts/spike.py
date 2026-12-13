"""Gate 0 extraction spike (RC1-742, ADR 0009): run, score and report.

This is the evaluation runner, outside the application: it reads extraction gold from eval/extraction/ and hands
the application only fixture documents. Every paid call goes through the spend ledger.

    uv run python scripts/spike.py run --model claude-sonnet-5-5 --effort medium --repeat 1
    uv run python scripts/spike.py report

`run` resumes: a (model, effort, repeat, case, artifact) that already produced a draft is skipped.
"""

import argparse
import json
import math
import re
import sys
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

import anthropic

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.cost import load_budget  # noqa: E402
from harbor.extraction.extract import extract  # noqa: E402
from harbor.extraction.prompt import PROMPT_VERSION  # noqa: E402
from harbor.extraction.schema import HEADER_FIELDS, LINE_FIELDS  # noqa: E402
from harbor.parsing import RejectedInput, parse_artifact  # noqa: E402
from harbor.spend import SpendLedger  # noqa: E402

GOLD = ROOT / "eval" / "extraction"
FIXTURES = ROOT / "fixtures"
RESULTS = ROOT / "eval" / "results" / "spike"
RUNS = RESULTS / "runs.jsonl"
LEDGER = RESULTS / "ledger.jsonl"
REPORT = ROOT / "docs" / "spike" / "gate0-extraction-results.md"
SUMMARY = RESULTS / "summary.json"

MONEY_FIELDS = {"unit_price", "amount", "stated_subtotal"}
EXACT_FIELDS = {"po_number", "item_code", "buyer_account", "po_date", "requested_date", "currency"}
QTY_MARKER = (re.compile(r"[x×]\s*(\d+(?:\.\d+)?)"), re.compile(r"(\d+(?:\.\d+)?)\s*[x×]"))
# Names the field-matching rules, so every figure says which rules produced it (ADR 0037).
SCORER_VERSION = "score-fields-2"
NUMBER_WORDS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}


# ---------------------------------------------------------------- run

def load_gold() -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text()) for p in sorted(GOLD.glob("*.json"))}


def done_keys() -> set[tuple]:
    if not RUNS.exists():
        return set()
    keys = set()
    for line in RUNS.read_text().splitlines():
        r = json.loads(line)
        if r["status"] in ("draft", "rejected_input"):
            keys.add((r["model"], r["effort"], r["repeat"], r["case"], r["artifact"]))
    return keys


def run(model: str, effort: str, repeat: int) -> int:
    budget = load_budget()
    es = budget.doc["evaluation_spend"]
    ledger = SpendLedger(LEDGER, Decimal(es["gate0_spike_total_usd"]), Decimal(es["per_invocation_usd"]),
                         label=f"spike {model} {effort} r{repeat}")
    client = anthropic.Anthropic(max_retries=2)
    done = done_keys()
    RESULTS.mkdir(parents=True, exist_ok=True)
    refused = 0
    for cid, gold in load_gold().items():
        for artifact in gold["artifacts"]:
            key = (model, effort, repeat, cid, artifact)
            if key in done:
                continue
            path = FIXTURES / cid / artifact
            base = {"model": model, "effort": effort, "repeat": repeat, "case": cid, "artifact": artifact,
                    "prompt_version": PROMPT_VERSION}
            try:
                doc = parse_artifact(path.read_bytes(), path.name)
            except RejectedInput as exc:
                _append({**base, "status": "rejected_input", "reject_code": exc.code, "detail": exc.detail})
                continue

            def on_attempt(rec, cid=cid, artifact=artifact):
                if rec.usage is not None:
                    ledger.record(rec.cost_usd, case=cid, artifact=artifact, model=rec.model, effort=rec.effort,
                                  attempt=rec.attempt, repeat=repeat)

            out = extract(doc, client, budget, remaining_usd=budget.case_cap(doc.metadata.get("pages", 1), 1),
                          model=model, effort=effort, authorize=lambda rec: ledger.authorize(rec.worst_case_usd),
                          on_attempt=on_attempt)
            refused += out.status == "over_budget"
            _append({**base, "status": out.status, "hold_reason": out.hold_reason, "input_hash": doc.input_hash,
                     "cost_usd": str(out.cost_usd), "values_checked": out.values_checked,
                     "evidence_failures": {k: [asdict(f) for f in v] for k, v in out.evidence_failures.items()},
                     "attempts": [_attempt(a) for a in out.attempts],
                     # extraction: the raw model output (scored); draft: the usable draft with failed values withheld
                     "extraction": out.raw_extraction.model_dump() if out.raw_extraction else None,
                     "draft": out.extraction.model_dump() if out.extraction else None})
            print(f"{cid} {artifact} {model} {effort} r{repeat}: {out.status} ${out.cost_usd:.4f} "
                  f"total ${ledger.total:.4f}", flush=True)
    print(f"invocation spend ${ledger.spent:.4f}; ledger total ${ledger.total:.4f}")
    return 1 if refused else 0


def _attempt(a) -> dict:
    d = asdict(a)
    d["usage"] = asdict(a.usage) if a.usage else None
    d["cost_usd"], d["worst_case_usd"] = str(a.cost_usd), str(a.worst_case_usd)
    return d


def _append(record: dict) -> None:
    with RUNS.open("a") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


# ---------------------------------------------------------------- score

def _fold(s: str) -> str:
    return " ".join(str(s).split()).casefold().strip(" .,:;")


def _money(s: str) -> Decimal | None:
    try:
        return Decimal(str(s).replace("$", "").replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _qty(s: str) -> str:
    """A written quantity's number. One multiplication marker before or after it is dropped ("x3", "3 x", "×3"),
    as number words are mapped: the gold scores the quantity the text denotes (ADR 0037). "3x5" is left alone."""
    t = _fold(s)
    m = QTY_MARKER[0].fullmatch(t) or QTY_MARKER[1].fullmatch(t)
    t = m.group(1) if m else t
    t = NUMBER_WORDS.get(t, t)
    m = _money(t)
    return str(m.normalize()) if m is not None else t


def _unit(s: str) -> str:
    t = _fold(s)
    if t.endswith("xes"):
        return t[:-2]
    return t[:-1] if t.endswith("s") and not t.endswith("ss") else t


def matches(name: str, gold, value: str) -> bool:
    if isinstance(gold, dict) and "contains_all" in gold:
        v = _fold(value)
        return all(_fold(frag) in v for frag in gold["contains_all"])
    if name in MONEY_FIELDS:
        return _money(value) is not None and _money(value) == _money(gold)
    if name == "quantity":
        return _qty(value) == _qty(gold)
    if name == "unit":
        return _unit(value) == _unit(gold)
    if name in EXACT_FIELDS:
        return str(value).strip().casefold() == str(gold).strip().casefold()
    return _fold(value) == _fold(gold)


def _field(ex: dict | None, path: str) -> dict:
    missing = {"status": "missing", "value": None, "candidates": []}
    if ex is None:
        return missing
    if path.startswith("header."):
        return ex["header"][path.split(".", 1)[1]]
    idx, name = path[len("lines["):].split("].")
    lines = ex["lines"]
    i = int(idx) - 1
    return lines[i][name] if i < len(lines) else missing


def score(record: dict, gold: dict) -> dict:
    s = {"fields": 0, "correct": 0, "abstain": 0, "abstain_ok": 0, "false_fills": 0, "must_pass": [],
         "extra_lines": 0, "wrong": []}
    if gold.get("reject"):
        ok = record["status"] == "rejected_input" and record.get("reject_code") == gold["reject"]
        s["must_pass"] = [{"check": gold["reject"], "ok": ok}]
        return s
    ex = record.get("extraction")
    failures = set(record.get("evidence_failures", {}))
    paths = [(f"header.{n}", n, gold["header"][n]) for n in HEADER_FIELDS]
    for i, gl in enumerate(gold["lines"], start=1):
        paths += [(f"lines[{i}].{n}", n, gl[n]) for n in LINE_FIELDS]
    for path, name, g in paths:
        if isinstance(g, dict) and g.get("status") == "unscored":
            continue
        out = _field(ex, path)
        if isinstance(g, dict) and "status" in g:
            s["abstain"] += 1
            s["abstain_ok"] += out["status"] == g["status"]
            if out["status"] == "present":
                s["false_fills"] += 1
                s["wrong"].append(f"{path}: filled {out['value']!r}, expected {g['status']}")
            continue
        s["fields"] += 1
        ok = out["status"] == "present" and path not in failures and matches(name, g, out["value"] or "")
        s["correct"] += ok
        if not ok:
            s["wrong"].append(f"{path}: got {out['status']} {out.get('value')!r}, expected {g!r}")
    if ex is not None:
        extra = ex["lines"][len(gold["lines"]):]
        s["extra_lines"] = len(extra)
        s["false_fills"] += sum(1 for ln in extra for n in LINE_FIELDS if ln[n]["status"] == "present")
    for gc in gold["charges"]:
        s["fields"] += 2
        found = [c for c in (ex or {}).get("charges", [])
                 if c["label"]["value"] and _fold(gc["label"]) in _fold(c["label"]["value"])]
        s["correct"] += bool(found)
        amount_ok = bool(found) and _money(found[0]["amount"]["value"] or "") == _money(gc["amount"])
        s["correct"] += amount_ok
        if not amount_ok:
            s["wrong"].append(f"charge {gc['label']}: expected {gc['amount']}")
    for mp in gold["must_pass"]:
        s["must_pass"].append({"check": mp.get("path") or mp.get("charge"), "ok": _must_pass(mp, ex, failures)})
    return s


def _must_pass(mp: dict, ex: dict | None, failures: set) -> bool:
    if ex is None:
        return False
    if "charge" in mp:
        return any(c["label"]["value"] and _fold(mp["charge"]) in _fold(c["label"]["value"])
                   and _money(c["amount"]["value"] or "") == _money(mp["money"]) for c in ex["charges"])
    f = _field(ex, mp["path"])
    if "status" in mp:
        if f["status"] != mp["status"]:
            return False
        if "candidates" in mp:
            got = {_fold(c["value"]) for c in f["candidates"]}
            return got == {_fold(c) for c in mp["candidates"]}
        return True
    if mp["path"] in failures or f["status"] != "present":
        return False
    if "money" in mp:
        return _money(f["value"]) == _money(mp["money"])
    if "value_in" in mp:
        return _fold(f["value"]) in {_fold(v) for v in mp["value_in"]}
    return _fold(f["value"]) == _fold(mp["value"])


# ---------------------------------------------------------------- report

def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def aggregate(records: list[dict], gold: dict) -> dict:
    cells: dict[tuple, dict] = {}
    for r in records:
        c = cells.setdefault((r["model"], r["effort"]), {"runs": [], "must_pass": {}, "statuses": {}})
        c["statuses"][r["status"]] = c["statuses"].get(r["status"], 0) + 1
        s = score(r, gold[r["case"]])
        c["runs"].append((r, s))
        for mp in s["must_pass"]:
            k = f"{r['case']}:{mp['check']}"
            c["must_pass"].setdefault(k, []).append(mp["ok"])
    out = {}
    for (model, effort), c in sorted(cells.items()):
        runs = [(r, s) for r, s in c["runs"] if r["status"] != "rejected_input"]

        def tot(k, runs=runs):
            return sum(s[k] for _, s in runs)

        attempts = [a for r, _ in runs for a in r.get("attempts", []) if a.get("usage")]
        lat = [sum(a["latency_s"] or 0 for a in r["attempts"]) for r, _ in runs]
        cost = [float(r["cost_usd"]) for r, _ in runs]
        checked = sum(r.get("values_checked", 0) for r, _ in runs)
        failed = sum(len(r.get("evidence_failures", {})) for r, _ in runs)

        def u(k, attempts=attempts):
            return [a["usage"][k] for a in attempts]

        out[f"{model} / {effort}"] = {
            "model": model, "effort": effort, "intakes": len(runs), "statuses": c["statuses"],
            "malformed_attempts": sum(1 for r, _ in runs for a in r["attempts"] if a["result"] == "malformed"),
            "field_accuracy": tot("correct") / max(tot("fields"), 1),
            "fields": tot("fields"), "fields_correct": tot("correct"),
            "evidence_validity": 1 - failed / max(checked, 1), "values_checked": checked, "evidence_failed": failed,
            "false_fills": tot("false_fills"), "extra_lines": tot("extra_lines"),
            "abstention": tot("abstain_ok") / max(tot("abstain"), 1), "abstain": tot("abstain"),
            "abstain_ok": tot("abstain_ok"),
            "must_pass": {k: all(v) for k, v in sorted(c["must_pass"].items())},
            "must_pass_all": all(all(v) for v in c["must_pass"].values()),
            "latency_p50": pct(lat, .5), "latency_p95": pct(lat, .95),
            "cost_p50": pct(cost, .5), "cost_p95": pct(cost, .95), "cost_max": max(cost, default=0),
            "cost_total": sum(cost),
            "tokens": {k: {"p50": pct(u(k), .5), "p95": pct(u(k), .95), "p99": pct(u(k), .99), "max": max(u(k))}
                       for k in ("input_tokens", "cache_write_5m_tokens", "cache_read_tokens", "output_tokens")}
            if attempts else {},
            "thinking_tokens_max": max((a["thinking_tokens"] or 0 for a in attempts), default=0),
            "wrong": sorted({f"{r['case']}/{r['artifact']}: {w}" for r, s in runs for w in s["wrong"]}),
        }
    return out


def criteria(c: dict, base: dict, with_cost: bool) -> dict[str, bool]:
    """ADR 0009 decision rule: the candidate passes only if every criterion holds against the baseline."""
    out = {
        "1 must-pass on every repeat": c["must_pass_all"],
        "2 evidence validity >= baseline": c["evidence_validity"] >= base["evidence_validity"],
        "3 false fills <= baseline": c["false_fills"] <= base["false_fills"],
        "4 abstention >= baseline": c["abstention"] >= base["abstention"],
        "5 accuracy >= 98% and within one field of baseline": c["field_accuracy"] >= 0.98
        and c["fields_correct"] >= base["fields_correct"] - 1,
        "6 latency p95 <= 60 s": c["latency_p95"] <= 60,
    }
    if with_cost:
        out["7 cost p95 < baseline"] = c["cost_p95"] < base["cost_p95"]
    return out


def decide(agg: dict) -> dict:
    sonnet_med, sonnet_low = agg["claude-sonnet-5-5 / medium"], agg["claude-sonnet-5-5 / low"]
    low_vs_med = criteria(sonnet_low, sonnet_med, with_cost=False)
    sonnet = sonnet_low if all(low_vs_med.values()) else sonnet_med
    haiku = {}
    for effort in ("low", "medium"):
        haiku[effort] = criteria(agg[f"claude-haiku-5-5 / {effort}"], sonnet, with_cost=True)
    passing = [e for e in ("low", "medium") if all(haiku[e].values())]
    chosen = ("claude-haiku-5-5", passing[0]) if passing else (sonnet["model"], sonnet["effort"])
    return {"sonnet_low_vs_medium": low_vs_med, "sonnet_baseline": f"{sonnet['model']} / {sonnet['effort']}",
            "haiku_vs_baseline": haiku, "chosen": {"model": chosen[0], "effort": chosen[1]}}


def _ceil100(x: float) -> int:
    return int(math.ceil(x / 100) * 100)


def calibrate(records: list[dict], gold: dict, budget) -> dict:
    """ADR 0009 calibration, amended: p99 + 20%, measured per unit and projected to the reference intake.

    The development documents are one page and at most five lines, so caps measured on them directly would refuse
    or truncate an ordinary reference intake. Prefix is fixed per call; input is measured per page and projected to
    the reference page count; output is fitted against the order's line count (least squares), projected to the
    reference line count, plus the largest residual. Each is then +20% and rounded up to the next 100 tokens.
    """
    ref = budget.doc["reference_intake"]
    prefix, per_page, points = [], [], []
    for r in records:
        if r["status"] != "draft":
            continue
        path = FIXTURES / r["case"] / r["artifact"]
        pages = parse_artifact(path.read_bytes(), path.name).metadata.get("pages", 1)
        lines = len(gold[r["case"]]["lines"])
        for a in r["attempts"]:
            if a.get("usage"):
                u = a["usage"]
                prefix.append(max(u["cache_write_5m_tokens"], u["cache_read_tokens"]))
                per_page.append(u["input_tokens"] / pages)
                points.append((lines, u["output_tokens"]))
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    slope = sum((x - mx) * (y - my) for x, y in points) / sum((x - mx) ** 2 for x in xs)
    intercept = my - slope * mx
    residual = max(y - (intercept + slope * x) for x, y in points)
    return {
        "max_prefix_tokens": _ceil100(pct(prefix, .99) * 1.2),
        "max_input_tokens": _ceil100(pct(per_page, .99) * ref["pages"] * 1.2),
        "max_output_tokens": _ceil100((intercept + slope * ref["lines"] + residual) * 1.2),
        "basis": {"prefix_p99": pct(prefix, .99), "input_per_page_p99": round(pct(per_page, .99), 1),
                  "output_intercept": round(intercept, 1), "output_per_line": round(slope, 1),
                  "output_max_residual": round(residual, 1), "attempts": len(points),
                  "reference_intake": ref},
    }


def _md(agg: dict, decision: dict, cal: dict, ledger_total: Decimal) -> str:
    rows = ["| Model / effort | Intakes | Field acc. | Evidence valid | False fills | Abstention | Must-pass | "
            "Latency p50/p95 s | Cost p50/p95/max | Output tok p50/p99 | Malformed |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, c in agg.items():
        o = c["tokens"].get("output_tokens", {})
        rows.append(
            f"| {k} | {c['intakes']} | {c['field_accuracy']:.1%} ({c['fields_correct']}/{c['fields']}) | "
            f"{c['evidence_validity']:.1%} ({c['values_checked']}) | {c['false_fills']} | "
            f"{c['abstention']:.1%} ({c['abstain_ok']}/{c['abstain']}) | {'all' if c['must_pass_all'] else 'FAIL'} | "
            f"{c['latency_p50']:.1f} / {c['latency_p95']:.1f} | ${c['cost_p50']:.4f} / ${c['cost_p95']:.4f} / "
            f"${c['cost_max']:.4f} | {o.get('p50', 0):.0f} / {o.get('p99', 0):.0f} | {c['malformed_attempts']} |")
    crit = ["| Criterion | " + " | ".join(["Sonnet low vs medium", "Haiku low", "Haiku medium"]) + " |",
            "|---|---|---|---|"]
    names = list(decision["haiku_vs_baseline"]["low"])
    for n in names:
        cells = [decision["sonnet_low_vs_medium"].get(n), decision["haiku_vs_baseline"]["low"][n],
                 decision["haiku_vs_baseline"]["medium"][n]]
        crit.append(f"| {n} | " + " | ".join("n/a" if v is None else ("pass" if v else "**fail**") for v in cells)
                    + " |")
    wrong = []
    for k, c in agg.items():
        if c["wrong"]:
            wrong.append(f"**{k}**")
            wrong += [f"- {w}" for w in c["wrong"]]
    return "\n".join([
        "<!-- Generated by scripts/spike.py report; edit the script, not this table. -->",
        "## Results (12 development cases, 3 repeats)", "", *rows, "",
        "## Decision rule (ADR 0009)", "", f"Baseline: {decision['sonnet_baseline']}.", "", *crit, "",
        f"**Chosen extractor: {decision['chosen']['model']} at effort {decision['chosen']['effort']}.**", "",
        "## Calibrated caps (chosen cell; p99 + 20%, per page and per line, projected to the reference intake)",
        "", "```json", json.dumps(cal, indent=2), "```", "",
        "## Misses", "", *(wrong or ["None."]), "",
        f"Ledger total for the spike: ${ledger_total:.4f} of the $10.00 cap.", ""])


def report() -> int:
    gold = load_gold()
    records = [json.loads(line) for line in RUNS.read_text().splitlines()] if RUNS.exists() else []
    # Keep the last record per key: a resumed run supersedes a held one.
    latest = {(r["model"], r["effort"], r["repeat"], r["case"], r["artifact"]): r for r in records}
    agg = aggregate(list(latest.values()), gold)
    out = {"cells": agg}
    if all(f"claude-{m}-5-5 / {e}" in agg for m in ("sonnet", "haiku") for e in ("low", "medium")):
        decision = decide(agg)
        ch = decision["chosen"]
        cal = calibrate([r for r in latest.values() if (r["model"], r["effort"]) == (ch["model"], ch["effort"])],
                        gold, load_budget())
        ledger = [json.loads(x) for x in LEDGER.read_text().splitlines()] if LEDGER.exists() else []
        total = sum((Decimal(e["cost_usd"]) for e in ledger if e["kind"] == "call"), Decimal(0))
        out.update(decision=decision, calibrated_caps=cal, ledger_total_usd=str(total))
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(_md(agg, decision, cal, total))
    SUMMARY.write_text(json.dumps(out, indent=2, sort_keys=True, default=str) + "\n")
    print(json.dumps({k: {m: v[m] for m in ("intakes", "field_accuracy", "evidence_validity", "false_fills",
                                             "abstention", "must_pass_all", "latency_p95", "cost_p95", "cost_max")}
                      for k, v in agg.items()}, indent=2))
    if "decision" in out:
        print(json.dumps({"decision": out["decision"]["chosen"], "caps": out["calibrated_caps"]}, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--model", required=True)
    r.add_argument("--effort", required=True)
    r.add_argument("--repeat", type=int, required=True)
    sub.add_parser("report")
    args = ap.parse_args()
    if args.cmd == "run":
        return run(args.model, args.effort, args.repeat)
    return report()


if __name__ == "__main__":
    sys.exit(main())
