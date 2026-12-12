"""Reconcile Datadog's cost estimate with the app's record (RC1-754, ADR 0033 section 7).

Reads what a replay or a paid run sent (eval/results/cost/<file>.json: its `version` label and, per model, the
token counts and the app-recorded cost), then asks Datadog for the same spans' totals, scoped to that label:

- **Tokens must be exactly equal.** We sent them; a difference is a defect in the emission or the intake.
- **Cost** is Datadog's own estimate (the spans carry no cost) against the app's record. They agree when, per model,
  the totals are within max(1%, $0.0001).
- **Points**: the count and per-model sum of `order_intake.intake.cost_usd` against what was sent, over every
  run given (points carry no version tag).

First it reads the unit metadata. `ml_obs.span.llm.total.cost` must be `nanodollar` and is divided by 1e9 here; our
metric must have no unit metadata. Any other answer stops the run, so a vendor change is visible rather than silent.
The app's numbers are never adjusted: a gap is reported with its category.

    uv run python scripts/reconcile_costs.py eval/results/cost/replay-<label>.json eval/results/cost/p1-<label>.json
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
TOLERANCE_PCT, TOLERANCE_USD = Decimal("0.01"), Decimal("0.0001")
DD_COST = "ml_obs.span.llm.total.cost"
OURS = "order_intake.intake.cost_usd"
TOKENS = {"input_tokens": "ml_obs.span.llm.input.tokens", "output_tokens": "ml_obs.span.llm.output.tokens",
          "total_tokens": "ml_obs.span.llm.total.tokens"}


def client() -> httpx.Client:
    keys = {"DD-API-KEY": os.environ.get("DD_API_KEY"), "DD-APPLICATION-KEY": os.environ.get("DD_APP_KEY")}
    if not all(keys.values()):
        raise SystemExit("DD_API_KEY and DD_APP_KEY are required")
    return httpx.Client(base_url=f"https://api.{os.environ.get('DD_SITE') or 'datadoghq.com'}", headers=keys,
                        timeout=30)


def unit(http: httpx.Client, metric: str) -> str | None:
    r = http.get(f"/api/v1/metrics/{metric}")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json().get("unit")


def scalar(http: httpx.Client, query: str, start: datetime, aggregator: str = "sum") -> dict[str, Decimal]:
    """One scalar query; returns {group: value}, with "" for an ungrouped answer."""
    body = {"data": {"type": "scalar_request", "attributes": {
        "from": int(start.timestamp() * 1000) - 3_600_000, "to": int(time.time() * 1000),
        "queries": [{"data_source": "metrics", "name": "q", "query": query, "aggregator": aggregator}]}}}
    r = http.post("/api/v2/query/scalar", json=body)
    r.raise_for_status()
    columns = r.json()["data"]["attributes"]["columns"]
    groups = [c for c in columns if c["type"] == "group"]
    [numbers] = [c for c in columns if c["type"] == "number"]
    n = len(numbers["values"])
    keys = [",".join("|".join(g["values"][i]) if isinstance(g["values"][i], list) else str(g["values"][i])
                     for g in groups) for i in range(n)] if groups else [""] * n
    return {k: Decimal(str(v)) for k, v in zip(keys, numbers["values"], strict=True) if v is not None}


def within(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= max(TOLERANCE_USD, abs(b) * TOLERANCE_PCT)


def spans(http: httpx.Client, sent: dict) -> dict:
    """One run's spans, scoped by its version label, against what it sent."""
    start = datetime.fromisoformat(sent["sent_at"])
    # Datadog lowercases tag values: the label is sent as written and queried lowercased.
    scope = f"ml_app:order-intake,version:{sent['label'].lower()}"
    dd_cost = scalar(http, f"sum:{DD_COST}{{{scope}}} by {{model_name}}.as_count()", start)
    dd_tokens = {k: scalar(http, f"sum:{m}{{{scope}}} by {{model_name}}.as_count()", start)
                 for k, m in TOKENS.items()}
    rows, ok = [], True
    for model, app in sent["per_model"].items():
        dd_usd = dd_cost.get(model, Decimal(0)) / Decimal(1_000_000_000)
        app_usd = Decimal(app["app_cost_usd"])
        token_match = {k: dd_tokens[k].get(model) == Decimal(app[k]) for k in TOKENS}
        cost_ok = within(dd_usd, app_usd)
        ok &= cost_ok and all(token_match.values())
        rows.append({"model": model, "calls": app["calls"], "app_usd": str(app_usd),
                     "datadog_usd": str(dd_usd.quantize(Decimal("0.000001"))),
                     "gap_usd": str((dd_usd - app_usd).quantize(Decimal("0.000001"))),
                     "gap_pct": str(((dd_usd - app_usd) / app_usd * 100).quantize(Decimal("0.01")))
                     if app_usd else None,
                     "cost_within_tolerance": cost_ok, "tokens_exact": token_match,
                     "datadog_tokens": {k: str(dd_tokens[k].get(model)) for k in TOKENS}})
    return {"label": sent["label"], "per_model": rows, "agrees": ok}


def points(http: httpx.Client, runs: list[dict]) -> dict:
    """Points carry no version tag (it would multiply series), so they are reconciled over every run given:
    service:dry-run, env:dev, from the first run's start. Pass every dry-run sender of the window."""
    start = min(datetime.fromisoformat(r["sent_at"]) for r in runs)
    scope = "service:dry-run,env:dev"
    count = scalar(http, f"count:{OURS}{{{scope}}}.as_count()", start).get("", Decimal(0))
    # .as_count() sums the values; without it a distribution's sum is averaged over the rollup interval.
    by_model = scalar(http, f"sum:{OURS}{{{scope}}} by {{model}}.as_count()", start)
    sent: dict = {}
    for r in runs:
        for model, app in r["per_model"].items():
            sent[model] = sent.get(model, Decimal(0)) + Decimal(app["app_cost_usd"])
    rows = [{"model": m, "sent_usd": str(sent.get(m, Decimal(0))), "datadog_usd": str(by_model.get(m, Decimal(0))),
             "gap_usd": str((by_model.get(m, Decimal(0)) - sent.get(m, Decimal(0))).quantize(Decimal("0.000001")))}
            for m in sorted(set(sent) | set(by_model))]
    return {"count_sent": sum(r["intakes"] for r in runs), "count_datadog": str(count), "per_model": rows}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sent", type=Path, nargs="+", help="replay-*.json and p1-*.json from eval/results/cost/")
    args = ap.parse_args()
    runs = [json.loads(p.read_text()) for p in args.sent]
    with client() as http:
        units = {DD_COST: unit(http, DD_COST), OURS: unit(http, OURS)}
        if units[DD_COST] != "nanodollar" or units[OURS] is not None:
            raise SystemExit(f"unit metadata changed: {units}; check before trusting any number (RC1-405)")
        result = {"units": units, "tolerance": f"max({TOLERANCE_PCT:%}, ${TOLERANCE_USD})",
                  "runs": [spans(http, r) for r in runs], "points": points(http, runs)}
    result["agrees"] = all(r["agrees"] for r in result["runs"])
    out = args.sent[0].parent / "reconciliation.json"
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main())
