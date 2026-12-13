"""Score a held-out run against the canonical answers and write the report (RC1-751, ADR 0034 sections 4-5).

Reads eval/results/heldout/run-<run>.json (the app's record, copied by tests/integration/paid/test_heldout_run.py),
the frozen config it names, the manifest, and eval/canonical/. Writes eval/results/heldout/score-<run>.json and
docs/heldout-report.md. No model calls. Only this script and the dev gold scripts read the answers; the runner never
does.

    uv run python scripts/heldout_score.py eval/results/heldout/run-<run>.json [--perf eval/results/perf/<x>.json]

Rules (ADR 0034 section 5): every figure carries its numerator and denominator; below 30 observations a figure is
"k of n" only, never a percentage; a target verdict is given only when a one-sided 95% exact (Clopper-Pearson) bound
settles it, otherwise "not established". Exposed cases are scored on their own rows and kept out of every total.
"""

import argparse
import json
import math
import sys
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts.gen_extraction_gold import pdf_gold, xlsx_gold  # noqa: E402
from scripts.spike import SCORER_VERSION  # noqa: E402
from scripts.spike import score as score_fields  # noqa: E402

CANONICAL = ROOT / "eval" / "canonical"
EXTRACTION = ROOT / "eval" / "extraction"
REPORT = ROOT / "docs" / "heldout-report.md"
TARGETS = ROOT / "config" / "targets.yaml"
MIN_RATE_N = 30
CONFIDENCE = 0.95
LINE_VALUES = ("base_qty", "unit_price", "price_unit", "line_amount", "price_source")


# --- statistics ------------------------------------------------------------------------------------------------------

def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), summed in log space: math.comb(n, i) overflows a float once n is in the
    hundreds (R2's field count), which the direct product did."""
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    lp, lq, ln_fact_n = math.log(p), math.log1p(-p), math.lgamma(n + 1)
    return min(1.0, math.fsum(math.exp(ln_fact_n - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp
                                       + (n - i) * lq) for i in range(k + 1)))


def bounds(k: int, n: int, confidence: float = CONFIDENCE) -> tuple[float, float]:
    """One-sided exact (Clopper-Pearson) lower and upper bounds on a rate from k successes in n trials."""
    alpha = 1 - confidence

    def solve(f, lo=0.0, hi=1.0):
        for _ in range(60):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if f(mid) else (lo, mid)
        return (lo + hi) / 2

    lower = 0.0 if k == 0 else solve(lambda p: 1 - _binom_cdf(k - 1, n, p) < alpha)
    upper = 1.0 if k == n else solve(lambda p: _binom_cdf(k, n, p) > alpha)
    return lower, upper


def floor_n(target: float, confidence: float = CONFIDENCE) -> int:
    """Observations needed, with none missed, for the lower bound to reach the target."""
    return math.ceil(math.log(1 - confidence) / math.log(target))


def figure(k: int, n: int) -> str:
    if n == 0:
        return "0 of 0 (nothing to score)"
    return f"{k} of {n}" if n < MIN_RATE_N else f"{k} of {n} ({k / n:.1%})"


def verdict(k: int, n: int, target: float) -> str:
    if n == 0:
        return "not established (n = 0)"
    lower, upper = bounds(k, n)
    if lower >= target:
        return "met"
    if upper < target:
        return "missed"
    return f"not established (n = {n}; needs >= {floor_n(target)} with none missed)"


# --- per case --------------------------------------------------------------------------------------------------------

def _gold(canon: dict) -> dict | None:
    if canon["format"] == "pdf":
        return {**pdf_gold(canon), "must_pass": []}
    if canon["format"] == "xlsx":
        return {**xlsx_gold(canon), "must_pass": []}
    if canon.get("split", "").startswith("heldout-"):   # written with the case by gen_heldout_N.py (ADR 0034 rev 4 D5)
        return json.loads((EXTRACTION / canon["split"] / f"{canon['case_id']}.json").read_text())
    return None   # email gold is hand-written for development cases only; the seed held-out email has none


def _seconds(a: str, b: str) -> float:
    return (datetime.fromisoformat(str(b)) - datetime.fromisoformat(str(a))).total_seconds()


def score_case(name: str, entry: dict, canon: dict) -> dict:
    exp = canon["expected"]
    out = {"case": name, "format": canon["format"], "layout": canon["layout"], "state": entry["state"],
           "delivered_as": entry.get("delivered_as"), "expected_outcome": exp["outcome"], "categories":
           canon["categories"], "alias_families": canon["alias_families"],
           **({"size_band": canon["size_band"]} if "size_band" in canon else {})}
    if entry["state"] != "recorded":
        out["failure"] = entry["state"]
        out["detail"] = entry.get("error") or entry.get("note")
        out["spent_usd"] = entry.get("spent_usd", "0")
        out["expected_blockers"] = len(exp["exceptions"])
        return out
    rec = entry["record"]
    ex = rec["extraction"] or {}
    draft = ex.get("draft")
    report_row = rec["report_1"]
    report = report_row["report"] if report_row else None
    out["extraction_status"] = ex.get("status")

    gold = _gold(canon)
    if gold is None:
        out["fields"] = {"scorable": False, "reason": "no extraction gold for email cases outside development"}
    else:
        failures = {e["field"] for e in ex.get("exceptions", []) if e.get("code") == "EVIDENCE_UNVERIFIED"}
        s = score_fields({"status": ex.get("status"), "extraction": draft, "evidence_failures": failures}, gold)
        got_lines = len(draft["lines"]) if draft else 0
        out["fields"] = {"scorable": True, "correct": s["correct"], "fields": s["fields"],
                         "abstain_ok": s["abstain_ok"], "abstain": s["abstain"], "false_fills": s["false_fills"],
                         "evidence_failures": len(failures), "missing_lines": max(0, len(gold["lines"]) - got_lines),
                         "extra_lines": s["extra_lines"], "lines_expected": len(gold["lines"]), "wrong": s["wrong"]}

    order = report["order"] if report else {"customer_id": None, "lines": [], "subtotal": None,
                                            "ship_to_address_id": None, "requested_date": None}
    out["customer"] = {"expected": exp["header"]["customer_id"], "got": order["customer_id"]}
    sku = Counter()
    values = Counter()
    misses = []
    got_lines = {ln["line"]: ln for ln in order["lines"]}
    for want in exp["lines"]:
        got = got_lines.get(want["line"], {})
        g = got.get("sku")
        if want.get("sku"):
            sku["resolvable"] += 1
            if g is None:
                sku["abstained_resolvable"] += 1
            else:
                sku["presented"] += 1
                sku["presented_correct"] += g == want["sku"]
                sku["correct"] += g == want["sku"]
                if g != want["sku"]:
                    misses.append(f"line {want['line']} sku {g} != {want['sku']}")
            if g == want["sku"]:
                for v in LINE_VALUES:
                    values["checked"] += 1
                    ok = got.get(v) == want.get(v)
                    values["correct"] += ok
                    if not ok:
                        misses.append(f"line {want['line']} {v}: {got.get(v)!r} != {want.get(v)!r}")
        else:
            sku["unresolvable"] += 1
            if g is None:
                sku["abstained_ok"] += 1
            else:
                sku["presented"] += 1
                misses.append(f"line {want['line']} filled {g}, expected an abstention")
    sku["extra_lines"] = max(0, len(order["lines"]) - len(exp["lines"]))
    out["sku"], out["line_values"] = dict(sku), dict(values)

    header = {}
    for name, got_v, want_v in (("po_number", order.get("po_number"), exp["header"]["po_number"]),
                                ("ship_to_address_id", order["ship_to_address_id"],
                                 exp["header"]["ship_to_address_id"]),
                                ("requested_date", order["requested_date"], exp["header"]["requested_date"]),
                                ("subtotal", order["subtotal"], exp.get("subtotal"))):
        header[name] = got_v == want_v
        if got_v != want_v:
            misses.append(f"{name}: {got_v!r} != {want_v!r}")
    out["header"] = header

    want = Counter((e["code"], e.get("line"), e.get("field")) for e in exp["exceptions"])
    raised = report["exceptions"] if report else []
    blocking = Counter((e["code"], e["line"], e["field"]) for e in raised if e["severity"] == "blocking")
    warned = Counter((e["code"], e["line"], e["field"]) for e in raised if e["severity"] != "blocking")
    out["exceptions"] = {"expected": [list(k) for k in want.elements()],
                         "raised_blocking": [list(k) for k in blocking.elements()],
                         "found": [list(k) for k in (want & blocking).elements()],
                         "missed": [list(k) for k in (want - blocking).elements()],
                         "extra": [list(k) for k in (blocking - want).elements()],
                         "severity_errors": [list(k) for k in ((want - blocking) & warned).elements()]}
    out["approvable"] = bool(report and report["approvable"])
    out["outcome_correct"] = out["approvable"] == (exp["outcome"] == "ready")
    out["clean_false_block"] = exp["outcome"] == "ready" and not out["approvable"]
    calls = rec["model_calls"]
    out["cost_usd"] = str(sum((Decimal(str(c["cost_usd"])) for c in calls if c["cost_usd"] is not None),
                              Decimal(0)))
    out["calls_sent"] = sum(1 for c in calls if c["result"] != "not_sent")
    out["model_latency_s"] = [float(c["latency_s"]) for c in calls if c["latency_s"] is not None]
    out["intake_to_review_s"] = (round(_seconds(rec["case"]["received_at"], report_row["created_at"]), 2)
                                 if report_row else None)
    out["pages"] = entry.get("pages")
    out["misses"] = misses
    return out


# --- totals ----------------------------------------------------------------------------------------------------------

def totals(rows: list[dict]) -> dict:
    t = Counter()
    per_type = {}
    latency, cost = [], []
    for r in rows:
        t["cases"] += 1
        if r["state"] != "recorded":
            t[f"failure:{r['state']}"] += 1
            t["expected_blockers_unscored"] += r.get("expected_blockers", 0)
            continue
        t["recorded"] += 1
        f = r["fields"]
        if f["scorable"]:
            for k in ("correct", "fields", "abstain_ok", "abstain", "false_fills", "evidence_failures",
                      "missing_lines", "extra_lines", "lines_expected"):
                t[f"fields.{k}"] += f[k]
        else:
            t["fields.unscorable_cases"] += 1
        t["customer.cases"] += 1
        t["customer.correct"] += r["customer"]["got"] == r["customer"]["expected"]
        for k, v in r["sku"].items():
            t[f"sku.{k}"] += v
        for k, v in r["line_values"].items():
            t[f"values.{k}"] += v
        for name, ok in r["header"].items():
            t[f"header.{name}.n"] += 1
            t[f"header.{name}.ok"] += ok
        e = r["exceptions"]
        t["exc.expected"] += len(e["expected"])
        t["exc.found"] += len(e["found"])
        t["exc.raised"] += len(e["raised_blocking"])
        t["exc.extra"] += len(e["extra"])
        t["exc.severity_errors"] += len(e["severity_errors"])
        for key, bucket in (("expected", "expected"), ("found", "found"), ("raised_blocking", "raised")):
            for code, *_ in e[key]:
                per_type.setdefault(code, Counter())[bucket] += 1
        t["outcome.correct"] += r["outcome_correct"]
        t["clean.cases"] += r["expected_outcome"] == "ready"
        t["clean.false_blocks"] += r["clean_false_block"]
        t["calls_sent"] += r["calls_sent"]
        t["technical_hold"] += r["extraction_status"] != "draft"
        cost.append(Decimal(r["cost_usd"]))
        if r["intake_to_review_s"] is not None:
            latency.append(r["intake_to_review_s"])
    return {"counts": dict(t), "per_type": {k: dict(v) for k, v in sorted(per_type.items())},
            "intake_to_review_s": latency, "cost_usd": [str(c) for c in cost]}


# --- report ----------------------------------------------------------------------------------------------------------

def _targets() -> dict:
    return yaml.safe_load(TARGETS.read_text())["targets"]


def quality_table(t: dict) -> list[str]:
    c, tg = t["counts"], _targets()
    rows = [
        ("Field extraction, exact normalized", c.get("fields.correct", 0), c.get("fields.fields", 0),
         float(tg["field_extraction"]["exact_normalized_accuracy_min"])),
        ("SKU top candidate on resolvable lines", c.get("sku.correct", 0), c.get("sku.resolvable", 0),
         float(tg["product_resolution"]["top_candidate_accuracy_min"])),
        ("Precision of SKUs presented as unambiguous", c.get("sku.presented_correct", 0), c.get("sku.presented", 0),
         float(tg["product_resolution"]["unambiguous_precision_min"])),
        ("Blocking exception recall", c.get("exc.found", 0), c.get("exc.expected", 0),
         float(tg["blocking_exceptions"]["heldout_recall_min"])),
    ]
    out = ["| Measure | Result | Proposed target | Verdict |", "|---|---|---|---|"]
    out += [f"| {m} | {figure(k, n)} | >= {target:.0%} | {verdict(k, n, target)} |" for m, k, n, target in rows]
    return out


def detail_table(t: dict) -> list[str]:
    c = t["counts"]
    g = c.get
    out = ["| Measure | Result | Denominator |", "|---|---|---|"]
    out += [
        f"| Cases recorded | {figure(g('recorded', 0), g('cases', 0))} | cases attempted |",
        *[f"| Failure: {k.split(':', 1)[1]} | {v} | cases attempted |" for k, v in sorted(c.items())
          if k.startswith("failure:")],
        f"| Technical holds after extraction | {figure(g('technical_hold', 0), g('recorded', 0))} | cases recorded |",
        f"| Fields correct | {figure(g('fields.correct', 0), g('fields.fields', 0))} | required observable fields "
        f"(cases with gold) |",
        f"| Expected abstentions honored | {figure(g('fields.abstain_ok', 0), g('fields.abstain', 0))} | fields "
        f"the gold expects missing, ambiguous or contradictory |",
        f"| False fills | {g('fields.false_fills', 0)} | counted, not a rate |",
        f"| Values withheld for invalid evidence | {g('fields.evidence_failures', 0)} | counted |",
        f"| Lines missing / extra | {g('fields.missing_lines', 0)} / {g('fields.extra_lines', 0)} | of "
        f"{g('fields.lines_expected', 0)} expected lines |",
        f"| Cases without extraction gold | {g('fields.unscorable_cases', 0)} | cases recorded |",
        f"| Customer resolved correctly | {figure(g('customer.correct', 0), g('customer.cases', 0))} | cases |",
        f"| SKU correct | {figure(g('sku.correct', 0), g('sku.resolvable', 0))} | resolvable lines |",
        f"| SKU abstained where resolvable | {g('sku.abstained_resolvable', 0)} | of {g('sku.resolvable', 0)} |",
        f"| SKU abstained where unresolvable (appropriate) | "
        f"{figure(g('sku.abstained_ok', 0), g('sku.unresolvable', 0))} | unresolvable lines |",
        f"| SKU coverage (presented) | "
        f"{figure(g('sku.presented', 0), g('sku.resolvable', 0) + g('sku.unresolvable', 0))} | all expected lines |",
        f"| Quantity, unit and price values | {figure(g('values.correct', 0), g('values.checked', 0))} | values on "
        f"lines with the right SKU |",
        f"| Blocking exceptions found | {figure(g('exc.found', 0), g('exc.expected', 0))} | expected blockers |",
        f"| Blocking exceptions that were expected (precision) | "
        f"{figure(g('exc.found', 0), g('exc.raised', 0))} | blockers raised |",
        f"| Severity errors (expected blocker raised as a warning) | {g('exc.severity_errors', 0)} | counted |",
        f"| Expected blockers not scored (case failed before review) | {g('expected_blockers_unscored', 0)} | "
        f"counted |",
        f"| Outcome correct (approvable vs ready) | {figure(g('outcome.correct', 0), g('recorded', 0))} | cases |",
        f"| Clean cases falsely blocked | {figure(g('clean.false_blocks', 0), g('clean.cases', 0))} | clean cases |",
        f"| Model calls sent | {g('calls_sent', 0)} | over {g('recorded', 0)} cases (retry amplification) |",
    ]
    return out


def _nearest_rank(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def size_band_table(rows: list[dict]) -> list[str]:
    """Intake-to-review and cost per case by size band (ADR 0034 sections 5-6). The operational targets apply to
    reference-size intakes only (10 lines, 5 pages); other bands are shown without a verdict."""
    op = _targets()["operational"]
    seconds, ceiling = float(op["intake_to_review_p95_seconds_max"]), Decimal(op["cost_per_intake_max_usd"])
    out = ["| Size band | Cases attempted / reaching review | Intake to review p50 / p95 / max | Within "
           f"{seconds:.0f} s | Cost per case max | At or under ${ceiling} |", "|---|---|---|---|---|---|"]
    for band in sorted({r.get("size_band") or "unbanded" for r in rows}):
        mine = [r for r in rows if (r.get("size_band") or "unbanded") == band]
        timed = [r["intake_to_review_s"] for r in mine if r.get("intake_to_review_s") is not None]
        costs = [Decimal(r["cost_usd"]) for r in mine if r["state"] == "recorded"]
        latency = (f"{_nearest_rank(timed, 0.5)} / {_nearest_rank(timed, 0.95)} / {max(timed)} s" if timed
                   else "none reached review")
        if band == "reference":
            within = figure(sum(t <= seconds for t in timed), len(timed))
            under = figure(sum(c <= ceiling for c in costs), len(costs))
        else:
            within = under = "n/a (targets are for reference size)"
        out.append(f"| {band} | {len(mine)} / {len(timed)} | {latency} | {within} | "
                   f"{'$' + str(max(costs)) if costs else 'n/a'} | {under} |")
    return out


def case_rows(rows: list[dict]) -> list[str]:
    out = ["| Case | Format, layout | Delivered as | State | Customer | SKUs | Blockers found / expected / extra | "
           "Outcome (approvable / expected) | Intake to review | Cost |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if r["state"] != "recorded":
            out.append(f"| {r['case']} | {r['format']}, {r['layout']} | {r.get('delivered_as') or 'n/a'} | "
                       f"**{r['state']}**: {r.get('detail')} | | | | | | ${r.get('spent_usd', '0')} |")
            continue
        e, s = r["exceptions"], r["sku"]
        cust = "right" if r["customer"]["got"] == r["customer"]["expected"] else \
            f"{r['customer']['got'] or 'unresolved'} (expected {r['customer']['expected'] or 'unresolved'})"
        out.append(f"| {r['case']} | {r['format']}, {r['layout']} | {r['delivered_as']} | {r['extraction_status']} | "
                   f"{cust} | {s.get('correct', 0)} of {s.get('resolvable', 0)} resolvable; "
                   f"{s.get('abstained_ok', 0)} of {s.get('unresolvable', 0)} abstentions | "
                   f"{len(e['found'])} / {len(e['expected'])} / {len(e['extra'])} | "
                   f"{r['approvable']} / {r['expected_outcome']} | {r['intake_to_review_s']} s | ${r['cost_usd']} |")
    return out


def perf_table(perf: dict | None) -> list[str]:
    if perf is None:
        return ["No performance profile file was given."]
    p = perf["profiles"]
    out = [f"Measured {perf['measured_at']} at `{perf['commit'][:8]}` on {perf['machine']['platform']} "
           f"({perf['machine']['cpus']} CPUs, Python {perf['machine']['python']}, {perf['machine']['postgres']}; "
           f"{perf['machine']['services']}). {perf['note']}", "",
           "| Profile | Proposed target | Measured p50 / p95 / max | n |", "|---|---|---|---|"]
    names = {"validation_pure": "Validation, 100-line draft, no external fetch (resolve + validate)",
             "validation_job": "Validation job, 100-line draft (claim, facts, report, commit)",
             "detail_api": "Detail API, 10 reviewers, 1,000 cases",
             "inbox_api": "Inbox API, 10 reviewers, 1,000 cases",
             "burst_intake": "Burst intake, 50 concurrent PDF uploads"}
    for key, label in names.items():
        r = p.get(key)
        if r is None:
            continue
        target = f"p95 < {r['target_p95_ms']} ms ({r['target']})" if "target_p95_ms" in r else r["target"]
        measured = (f"{r['p50_ms']} / {r['p95_ms']} / {r['max_ms']} ms" if r.get("n") else
                    f"not measurable: {r.get('reason')}")
        out.append(f"| {label} | {target} | {measured} | {r.get('n', 0)} |")
    return out


def key_mismatches(rows: list[dict]) -> list[str]:
    """Expected blockers missed only by key: the same code was raised as blocking on the same line under another
    field (ADR 0041 annotation pack, Q-A). Shown apart, never rescored: each still counts as a miss and an extra."""
    out = []
    for r in rows:
        if r["state"] != "recorded":
            continue
        extra = [tuple(k) for k in r["exceptions"]["extra"]]
        for code, line, field in (tuple(k) for k in r["exceptions"]["missed"]):
            other = [f for c, ln, f in extra if c == code and ln == line and f != field]
            if other:
                out.append(f"- {r['case']}: {code} expected on `{field}`, raised on `{other[0]}` "
                           f"({'line ' + str(line) if line else 'order'})")
    return out or ["- none"]


def render(run: dict, cfg: dict, groups: dict[str, list[dict]], perf: dict | None, notes: str,
           apart: dict[str, list[dict]] | None = None) -> str:
    lines = [
        f"# Held-out evaluation report: {cfg['run']}",
        "",
        "Generated by `scripts/heldout_score.py` from the application's own record of one scored run. Edit the notes "
        f"file (`{cfg.get('notes', 'n/a')}`), not this file. Everything here is synthetic: Harbor Office Supply, its "
        "customers and documents are fictional, and no figure here is a measure of real operator time or customer "
        "demand.",
        "",
        "## Frozen configuration",
        "",
        f"- Config `{run['config']}`, committed before the first call; code `{cfg['code_commit'][:8]}`, run from "
        f"`{run['git_head'][:8]}`.",
        f"- Manifest `{cfg['manifest']['path']}` (`{cfg['manifest']['sha256'][:12]}…`), frozen "
        f"{cfg['manifest']['frozen']}.",
        "- Versions: " + ", ".join(f"{k} `{v}`" for k, v in cfg["versions"].items()) + ".",
        f"- Facts: {cfg['facts']}. Delivery: {cfg['delivery']}.",
        f"- Spend: ${run.get('spent_usd', '0')} of a ${cfg['spend_cap_usd']} cap (approved {cfg['cap_approved']}). "
        f"Run {run['started_at']} to {run.get('finished_at', 'unfinished')}.",
        "",
    ]
    if cfg.get("disclosures"):
        lines += ["## Independence", "", *[f"- {d}" for d in cfg["disclosures"]], ""]
    for title, rows in groups.items():
        if not rows:
            continue
        t = totals(rows)
        lines += [f"## {title}", "", *case_rows(rows), "", *detail_table(t), "",
                  "Exceptions by type (expected / found / raised as blocking):", ""]
        lines += [f"- {code}: {v.get('expected', 0)} / {v.get('found', 0)} / {v.get('raised', 0)}"
                  for code, v in t["per_type"].items()] or ["- none"]
        lines += ["", "Against the proposed targets (`config/targets.yaml`):", "", *quality_table(t), ""]
        if any(r.get("size_band") for r in rows):
            lines += ["By size band (p95 is nearest-rank; below 30 cases read it as the k-th slowest):", "",
                      *size_band_table(rows), ""]
        for r in rows:
            if r.get("misses") or (r.get("fields", {}).get("wrong")):
                lines.append(f"- {r['case']} misses: " + "; ".join(r.get("misses", []) +
                                                                   r.get("fields", {}).get("wrong", [])))
        if cfg.get("show_key_mismatches"):
            lines += ["Missed only by key (same code and line, another field; each still counts as a miss and an "
                      "extra):", "", *key_mismatches(rows)]
        lines.append("")
    for title, rows in (apart or {}).items():
        lines += [f"## {title}", "", "Shown apart for reading; these cases are also counted in the totals above.",
                  "", *case_rows(rows), "", *detail_table(totals(rows)), ""]
    lines += ["## Performance profiles: proposed vs measured", "", *perf_table(perf), "", notes.strip(), ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path)
    ap.add_argument("--perf", type=Path)
    ap.add_argument("--out", type=Path, default=REPORT)
    args = ap.parse_args()
    run = json.loads(args.run.read_text())
    cfg = json.loads((ROOT / run["config"]).read_text())
    manifest = json.loads((ROOT / cfg["manifest"]["path"]).read_text())
    exposed = set(cfg.get("exposed", []))
    scored = {}
    for case in manifest["cases"]:
        name = case["case_id"]
        entry = run["cases"].get(name, {"state": "not_run"})
        scored[name] = score_case(name, entry, json.loads((CANONICAL / f"{name}.json").read_text()))
    groups = {f"{cfg['set_title']} (excluding exposed cases)": [r for n, r in scored.items() if n not in exposed],
              "Exposed cases (scored on their own, outside every total)": [r for n, r in scored.items()
                                                                          if n in exposed]}
    perf = json.loads(args.perf.read_text()) if args.perf else None
    notes = (ROOT / cfg["notes"]).read_text() if cfg.get("notes") and (ROOT / cfg["notes"]).exists() else ""
    out = args.run.parent / args.run.name.replace("run-", "score-")
    out.write_text(json.dumps({"run": cfg["run"], "scorer": SCORER_VERSION, "cases": scored,
                               "totals": {k: totals(v) for k, v in groups.items()}}, indent=2, default=str) + "\n")
    apart = {title: [scored[n] for n in ids] for title, ids in cfg.get("shown_apart", {}).items()}
    args.out.write_text(render(run, cfg, groups, perf, notes, apart))
    print(f"wrote {out} and {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
