"""Reconcile Datadog's cost estimate with the app's record (RC1-754, ADR 0033 section 7).

Reads what a replay or a paid run sent (eval/results/cost/<file>.json: its `version` label and, per model, the
token counts and the app-recorded cost), then asks Datadog for the same spans' totals, scoped to that label:

- **Tokens must be exactly equal.** We sent them; a difference is a defect in the emission or the intake.
- **Cost** is Datadog's own estimate (the spans carry no cost) against the app's record. They agree when, per model,
  the totals are within max(1%, $0.0001).
- **Points**: the count and sum of `harbor.intake.cost_usd` against what was sent.

First it reads the unit metadata. `ml_obs.span.llm.total.cost` must be `nanodollar` and is divided by 1e9 here; our
metric must have no unit metadata. Any other answer stops the run, so a vendor change is visible rather than silent.
The app's numbers are never adjusted: a gap is reported with its category.

    uv run python scripts/reconcile_costs.py eval/results/cost/replay-<label>.json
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
    keys = [",".join(v) for v in groups[0]["values"]] if groups else [""] * len(numbers["values"])
    return {k: Decimal(str(v)) for k, v in zip(keys, numbers["values"], strict=True) if v is not None}


def within(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= max(TOLERANCE_USD, abs(b) * TOLERANCE_PCT)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sent", type=Path, help="a replay-*.json or p1-*.json from eval/results/cost/")
    args = ap.parse_args()
    sent = json.loads(args.sent.read_text())
    label, start = sent["label"], datetime.fromisoformat(sent["sent_at"])
    scope = f"ml_app:order-intake,version:{label}"
    with client() as http:
        units = {DD_COST: unit(http, DD_COST), "harbor.intake.cost_usd": unit(http, "harbor.intake.cost_usd")}
        if units[DD_COST] != "nanodollar" or units["harbor.intake.cost_usd"] is not None:
            raise SystemExit(f"unit metadata changed: {units}; check before trusting any number (RC1-405)")
        dd_cost = scalar(http, f"sum:{DD_COST}{{{scope}}} by {{model_name}}.as_count()", start)
        dd_tokens = {k: scalar(http, f"sum:{m}{{{scope}}} by {{model_name}}.as_count()", start)
                     for k, m in TOKENS.items()}
        # Points carry no version tag (it would multiply series); the replay is the only dry-run sender in its
        # window, so service:dry-run plus the window scopes them. A P1 run uses its own window the same way.
        point_scope = f"service:{sent['service']},env:{sent['env']}"
        points = {"count": scalar(http, f"count:harbor.intake.cost_usd{{{point_scope}}}.as_count()", start),
                  "sum": scalar(http, f"sum:harbor.intake.cost_usd{{{point_scope}}}", start)}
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
                     "cost_within_tolerance": cost_ok,
                     "tokens_exact": token_match,
                     "datadog_tokens": {k: str(dd_tokens[k].get(model)) for k in TOKENS}})
    result = {"label": label, "units": units, "tolerance": f"max({TOLERANCE_PCT:%}, ${TOLERANCE_USD})",
              "per_model": rows, "points": {k: {g: str(v) for g, v in d.items()} for k, d in points.items()},
              "points_sent": sent["intakes"], "agrees": ok}
    out = args.sent.with_name(args.sent.stem + "-reconciliation.json")
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main())
