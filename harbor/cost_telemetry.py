"""Cost per intake mirrored to Datadog (RC1-754, ADR 0033). The app does not depend on Datadog.

    python -m harbor.cost_telemetry flush     # send every emission that has no `sent` record

- **Outbox.** `record_emission` runs inside the transaction that records a case's model-final extraction outcome. It
  writes one `cost_emissions` row (the KPI from harbor.cost_kpi and its tags), under a savepoint, so a failure here
  is logged by code and never fails the outcome.
- **Send.** After commit, `Sender` (a daemon thread with a bounded queue) or `flush` builds the payloads from the
  database and hands them to a `Writer`. Every byte that leaves for Datadog passes through `Writer.send`, which is
  what the telemetry canary suite captures (ADR 0032, ADR 0033 section 8).
- **Off by default.** Without DD_API_KEY there is no writer: the outbox row is still written and the send is recorded
  as `disabled`.
- **Allow-listed payloads.** Spans carry ids, codes, versions, enums and token counts. Never a request, response,
  `detail` text or a cost: Datadog prices the tokens itself, so the reconciliation compares two estimates rather
  than one number with itself.
"""

import argparse
import logging
import os
import queue
import secrets
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

import httpx
import psycopg

from harbor import cost_kpi
from harbor.cost import Budget
from harbor.db import connect

log = logging.getLogger("harbor.cost_telemetry")

ROOT = Path(__file__).resolve().parent.parent
ML_APP = "order-intake"
SERVICE = "order-intake-desk"
INTAKE_METRIC = "order_intake.intake.cost_usd"
ORDER_GAUGES = ("order_intake.orders.model_spend_usd", "order_intake.orders.confirmed",
                "order_intake.orders.cost_per_confirmed_usd")
SEND_TIMEOUT_S = 2.0
QUEUE_SIZE = 256
URLS = {
    "spans": "https://api.{site}/api/intake/llm-obs/v1/trace/spans",
    "distribution": "https://api.{site}/api/v1/distribution_points",
    "series": "https://api.{site}/api/v2/series",
}
GAUGE = 3   # v2 series `type` enum: 0 unspecified, 1 count, 2 rate, 3 gauge


def package_version() -> str:
    try:
        return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "unknown"


@dataclass(frozen=True)
class Config:
    env: str
    version: str
    service: str = SERVICE
    site: str = "datadoghq.com"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(env=os.environ.get("DD_ENV") or "dev", version=os.environ.get("DD_VERSION") or package_version(),
                   service=os.environ.get("DD_SERVICE") or SERVICE, site=os.environ.get("DD_SITE") or "datadoghq.com")

    def base_tags(self) -> list[str]:
        # `version` is required at trace level, or the LLM Obs intake drops a root span's tags from its metrics.
        return [f"service:{self.service}", f"env:{self.env}", f"version:{self.version}"]


class Writer(Protocol):
    def send(self, kind: str, body: dict) -> None:
        """Deliver one payload (`spans`, `distribution` or `series`), or raise."""


class HttpWriter:
    """Posts to Datadog with the API key. One attempt, a short timeout; any non-2xx raises."""

    def __init__(self, api_key: str, site: str = "datadoghq.com", timeout: float = SEND_TIMEOUT_S,
                 transport: httpx.BaseTransport | None = None):
        self.site = site
        self.client = httpx.Client(timeout=timeout, transport=transport,
                                   headers={"DD-API-KEY": api_key, "Content-Type": "application/json"})

    def send(self, kind: str, body: dict) -> None:
        self.client.post(URLS[kind].format(site=self.site), json=body).raise_for_status()


def writer_from_env() -> Writer | None:
    key = os.environ.get("DD_API_KEY")
    return HttpWriter(key, os.environ.get("DD_SITE") or "datadoghq.com") if key else None


# --- outbox --------------------------------------------------------------------------------------------------------

def record_emission(conn: psycopg.Connection, budget: Budget, case_id: str, outcome: str, pages: int,
                    lines: int) -> bool:
    """Write the case's cost-per-intake row, inside the caller's outcome transaction. Returns True when written."""
    try:
        with conn.transaction():   # a savepoint: a failure here rolls back only this, never the outcome
            cost = cost_kpi.intake_cost(conn, case_id)
            tags = cost_kpi.intake_tags(conn, budget, case_id, cost, outcome, pages, lines)
            row = conn.execute(
                "INSERT INTO cost_emissions (case_id, cost_usd, settled_usd, unsettled_reserved_usd, "
                "billing_unknown_usd, calls_sent, pages, lines, outcome, format, customer, model, attempt_count, "
                "size_band) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (case_id) DO NOTHING RETURNING case_id",
                (case_id, cost.cost_usd, cost.settled_usd, cost.unsettled_reserved_usd, cost.billing_unknown_usd,
                 cost.calls_sent, pages, lines, tags.outcome, tags.format, tags.customer, tags.model,
                 tags.attempt_count, tags.size_band)).fetchone()
    except Exception as exc:   # telemetry bookkeeping never fails a job (ADR 0033 section 1)
        log.error("COST_EMISSION_FAILED case %s: %s", case_id, type(exc).__name__)
        return False
    if row is None:
        log.warning("COST_EMISSION_EXISTS case %s: kept the first emission", case_id)
        return False
    return True


# --- payloads ------------------------------------------------------------------------------------------------------

def _new_id() -> str:
    return str(secrets.randbelow(10**18) + 10**18)


def _ns(t: datetime) -> int:
    return int(t.timestamp() * 1_000_000_000)


def _latency_ns(call: dict) -> int:
    latency = call["latency_s"]
    return max(1, int(Decimal(latency) * 1_000_000_000)) if latency is not None else 1


def call_metrics(usage: dict | None) -> dict[str, float]:
    """Token counts as LLM Obs names them. `input_tokens` is the whole prompt, cache reads and writes included."""
    if not usage:
        return {}
    writes = usage.get("cache_write_5m_tokens", 0) + usage.get("cache_write_1h_tokens", 0)
    reads = usage.get("cache_read_tokens", 0)
    prompt = usage.get("input_tokens", 0) + writes + reads
    out = usage.get("output_tokens", 0)
    return {"input_tokens": float(prompt), "output_tokens": float(out), "total_tokens": float(prompt + out),
            "cache_read_input_tokens": float(reads), "cache_write_input_tokens": float(writes)}


_CALL_COLUMNS = ("SELECT id, attempt, model, effort, result, stop_reason, state, usage, latency_s, billing_unknown, "
                 "detail, price_table_version, budget_version, created_at, settled_at FROM model_calls m "
                 f"WHERE m.case_id = %s AND m.state = 'settled' AND {cost_kpi.SENT} ORDER BY m.id")


def spans_payload(emission: dict, calls: list[dict], cfg: Config) -> dict:
    """One trace per case: a workflow root and an llm span per settled call that was sent. A reserved-but-unsettled
    call measured nothing and is not sent; the app counts it at its worst case (ADR 0033 section 2)."""
    case_id = str(emission["case_id"])
    trace_id, root_id = _new_id(), _new_id()
    # The intake rejects a span whose duration is not positive: every duration is at least 1 ns.
    start = min((c["created_at"] for c in calls), default=emission["created_at"])
    root_end = max([_ns(start) + 1] + [_ns(c["created_at"]) + _latency_ns(c) for c in calls]
                   + [_ns(c["settled_at"]) for c in calls if c["settled_at"]])
    common = [f"case_id:{case_id}", f"customer:{emission['customer']}"]
    spans = [{"name": "intake.extraction", "span_id": root_id, "trace_id": trace_id, "parent_id": "undefined",
              "start_ns": _ns(start), "duration": root_end - _ns(start), "status": "ok",
              "tags": common, "meta": {"kind": "workflow"}, "metrics": {}}]
    for c in calls:
        unknown = bool(c["billing_unknown"]) or cost_kpi.BILLING_UNKNOWN_MARKER in (c["detail"] or "")
        spans.append({
            "name": "extraction.attempt", "span_id": _new_id(), "trace_id": trace_id, "parent_id": root_id,
            "start_ns": _ns(c["created_at"]), "duration": _latency_ns(c),
            "status": "ok" if c["result"] == "ok" else "error",
            "tags": common + [f"model_call_id:{c['id']}", f"attempt:{c['attempt']}", f"result:{c['result']}",
                              f"stop_reason:{c['stop_reason'] or 'none'}", f"effort:{c['effort']}",
                              f"price_table_version:{c['price_table_version']}",
                              f"budget_version:{c['budget_version']}",
                              f"billing_unknown:{'true' if unknown else 'false'}"],
            "meta": {"kind": "llm", "model_name": c["model"], "model_provider": "anthropic"},
            "metrics": {} if unknown else call_metrics(c["usage"])})
    trace_tags = cfg.base_tags() + [f"run_outcome:{emission['outcome']}", f"run_format:{emission['format']}",
                                    f"run_size_band:{emission['size_band']}",
                                    f"run_attempt_count:{emission['attempt_count']}"]
    return {"data": {"type": "span", "attributes": {"ml_app": ML_APP, "tags": trace_tags, "spans": spans}}}


def emission_tags(emission: dict, cfg: Config) -> list[str]:
    return [f"service:{cfg.service}", f"env:{cfg.env}", f"outcome:{emission['outcome']}",
            f"format:{emission['format']}", f"customer:{emission['customer']}", f"model:{emission['model']}",
            f"attempt_count:{emission['attempt_count']}", f"size_band:{emission['size_band']}"]


def distribution_payload(emission: dict, cfg: Config) -> dict:
    ts = int(emission["created_at"].timestamp())
    return {"series": [{"metric": INTAKE_METRIC, "points": [[ts, [float(emission["cost_usd"])]]],
                        "tags": emission_tags(emission, cfg)}]}


def gauges_payload(epoch: cost_kpi.EpochCost, cfg: Config, ts: int) -> dict:
    tags = [f"service:{cfg.service}", f"env:{cfg.env}", f"dataset_epoch:{epoch.epoch}"]
    values = [(ORDER_GAUGES[0], float(epoch.spend_usd)), (ORDER_GAUGES[1], float(epoch.confirmed_orders))]
    if epoch.cost_per_confirmed_order_usd is not None:   # no orders yet: no ratio, rather than a fake zero
        values.append((ORDER_GAUGES[2], float(epoch.cost_per_confirmed_order_usd)))
    return {"series": [{"metric": m, "type": GAUGE, "points": [{"timestamp": ts, "value": v}], "tags": tags}
                       for m, v in values]}


def payloads(conn: psycopg.Connection, case_id: str, cfg: Config) -> list[tuple[str, dict]]:
    emission = conn.execute("SELECT * FROM cost_emissions WHERE case_id = %s", (case_id,)).fetchone()
    if emission is None:
        return []
    calls = conn.execute(_CALL_COLUMNS, (case_id,)).fetchall()
    epoch = conn.execute("SELECT dataset_epoch FROM cases WHERE id = %s", (case_id,)).fetchone()["dataset_epoch"]
    ts = int(emission["created_at"].timestamp())
    return [("spans", spans_payload(emission, calls, cfg)), ("distribution", distribution_payload(emission, cfg)),
            ("series", gauges_payload(cost_kpi.epoch_cost(conn, epoch), cfg, ts))]


# --- sending -------------------------------------------------------------------------------------------------------

def _failure(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__} status={status}" if status is not None else type(exc).__name__


def _record(conn: psycopg.Connection, case_id: str, result: str, detail: str | None = None) -> None:
    conn.execute("INSERT INTO cost_emission_sends (case_id, result, detail) VALUES (%s, %s, %s)",
                 (case_id, result, detail))


def send_case(conn: psycopg.Connection, case_id: str, writer: Writer | None, cfg: Config) -> str:
    """Send one case's emission and record the result. Never raises. Returns `sent`, `failed`, `disabled` or
    `missing` (no emission row)."""
    try:
        built = payloads(conn, case_id, cfg)
        if not built:
            return "missing"
        if writer is None:
            _record(conn, case_id, "disabled")
            return "disabled"
        try:
            for kind, body in built:
                writer.send(kind, body)
        except Exception as exc:
            log.warning("COST_SEND_FAILED case %s: %s", case_id, _failure(exc))
            _record(conn, case_id, "failed", _failure(exc)[:120])
            return "failed"
        _record(conn, case_id, "sent")
        return "sent"
    except Exception as exc:   # the database or a payload bug: log by code, never raise into the worker
        log.error("COST_SEND_ERROR case %s: %s", case_id, type(exc).__name__)
        return "failed"


class Sender:
    """Sends after commit, off the job path: `notify` never blocks and never raises."""

    def __init__(self, database_url: str, writer: Writer | None, cfg: Config):
        self.database_url, self.writer, self.cfg = database_url, writer, cfg
        self.queue: queue.Queue[str | None] = queue.Queue(QUEUE_SIZE)
        self.thread = threading.Thread(target=self._run, name="cost-telemetry", daemon=True)

    def start(self) -> "Sender":
        self.thread.start()
        return self

    def notify(self, case_id: str) -> None:
        try:
            self.queue.put_nowait(case_id)
        except queue.Full:   # the row stays unsent; `flush` picks it up
            log.warning("COST_QUEUE_FULL case %s: left for flush", case_id)

    def stop(self, timeout: float = SEND_TIMEOUT_S * 4) -> None:
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        self.thread.join(timeout)

    def _run(self) -> None:
        while (case_id := self.queue.get()) is not None:
            try:
                with connect(self.database_url) as conn:
                    conn.autocommit = True
                    send_case(conn, case_id, self.writer, self.cfg)
            except Exception as exc:
                log.error("COST_SEND_ERROR case %s: %s", case_id, type(exc).__name__)


def unsent(conn: psycopg.Connection) -> list[str]:
    return [r["case_id"] for r in conn.execute(
        "SELECT e.case_id::text FROM cost_emissions e WHERE NOT EXISTS "
        "(SELECT 1 FROM cost_emission_sends s WHERE s.case_id = e.case_id AND s.result = 'sent') "
        "ORDER BY e.created_at").fetchall()]


def flush(database_url: str, writer: Writer, cfg: Config) -> dict[str, int]:
    counts: dict[str, int] = {}
    with connect(database_url) as conn:
        conn.autocommit = True
        for case_id in unsent(conn):
            result = send_case(conn, case_id, writer, cfg)
            counts[result] = counts.get(result, 0) + 1
    return counts


Notify = Callable[[str], None]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["flush"])
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    writer = writer_from_env()
    if writer is None:
        raise SystemExit("DD_API_KEY is not set: nothing to send to")
    print(flush(os.environ["HARBOR_DATABASE_URL"], writer, Config.from_env()))



if __name__ == "__main__":
    main()
