"""Replay the Gate 0 spike's recorded calls to Datadog as dry-run spans (RC1-754, ADR 0033 section 7). No model
spend.

Each of the spike's settled attempts (`eval/results/spike/runs.jsonl`: real usage, the cost the ledger recorded) is
sent through the app's own payload builders (harbor.cost_telemetry) as one trace per intake, tagged
`service:dry-run`, `env:dev` and a `version` label unique to this replay. Datadog prices the tokens itself, so the
reconciliation (scripts/reconcile_costs.py) compares its estimate with the spike's record on 144 real token profiles.
Every intake also sends its `order_intake.intake.cost_usd` point, which gives Datadog the metric before its tag
configuration is created. `service:dry-run` is excluded from every estate cost monitor and SLO, and from the
order-intake monitor (env:prod only).

    uv run python scripts/replay_spike_spans.py --dry-run    # build and count, send nothing
    uv run python scripts/replay_spike_spans.py              # needs DD_API_KEY

Writes eval/results/cost/replay-<label>.json: what was sent, per model, for the reconciliation.
"""

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.cost_kpi import attempt_bucket  # noqa: E402
from harbor.cost_telemetry import (  # noqa: E402
    Config,
    HttpWriter,
    call_metrics,
    distribution_payload,
    spans_payload,
)

RUNS = ROOT / "eval" / "results" / "spike" / "runs.jsonl"
OUT = ROOT / "eval" / "results" / "cost"
FORMATS = {"LF": "pdf", "SD": "xlsx", "DG": "eml"}


def intakes() -> list[dict]:
    return [r for r in map(json.loads, RUNS.read_text().splitlines()) if r.get("attempts")]


def build(record: dict, n: int, now: datetime) -> tuple[dict, list[dict]]:
    """An outbox row and its model_calls rows, shaped as harbor.cost_telemetry reads them from the database."""
    start = now - timedelta(minutes=50) + timedelta(seconds=10 * n)
    calls = []
    for a in record["attempts"]:
        calls.append({"id": n * 10 + a["attempt"], "attempt": a["attempt"], "model": a["model"],
                      "effort": a["effort"], "result": a["result"], "stop_reason": a["stop_reason"],
                      "state": "settled", "usage": a["usage"], "latency_s": Decimal(str(a["latency_s"])),
                      "billing_unknown": False, "detail": None, "price_table_version": a["price_table_version"],
                      "budget_version": "replay", "created_at": start, "settled_at": start})
    models = {a["model"] for a in record["attempts"]}
    emission = {"case_id": f"spike-{record['case']}-{record['artifact']}-{n}", "created_at": start,
                "cost_usd": Decimal(record["cost_usd"]), "outcome": "draft",
                "format": FORMATS[record["case"][:2]], "customer": "unresolved",
                "model": models.pop() if len(models) == 1 else "mixed",
                "attempt_count": attempt_bucket(len(calls)), "size_band": "reference"}
    return emission, calls


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="build and count; send nothing")
    args = ap.parse_args()
    now = datetime.now(UTC)
    label = f"rc1-754-replay-{now:%Y%m%dT%H%M%S}"
    cfg = Config(env="dev", version=label, service="dry-run")
    writer = None
    if not args.dry_run:
        key = os.environ.get("DD_API_KEY")
        if not key:
            raise SystemExit("DD_API_KEY is not set")
        writer = HttpWriter(key, os.environ.get("DD_SITE") or "datadoghq.com", timeout=15)
    per_model: dict = defaultdict(lambda: defaultdict(Decimal))
    sent = 0
    for n, record in enumerate(intakes()):
        emission, calls = build(record, n, now)
        for c, a in zip(calls, record["attempts"], strict=True):
            m = per_model[c["model"]]
            for k, v in call_metrics(c["usage"]).items():
                m[k] += Decimal(int(v))
            m["app_cost_usd"] += Decimal(a["cost_usd"])
            m["calls"] += 1
        if writer:
            writer.send("spans", spans_payload(emission, calls, cfg))
            writer.send("distribution", distribution_payload(emission, cfg))
        sent += 1
    result = {"label": label, "sent_at": now.isoformat(timespec="seconds"), "dry_run": args.dry_run,
              "intakes": sent, "service": cfg.service, "env": cfg.env,
              "per_model": {m: {k: str(v) for k, v in d.items()} for m, d in per_model.items()}}
    OUT.mkdir(parents=True, exist_ok=True)
    if not args.dry_run:
        (OUT / f"replay-{label}.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
