"""RC1-754 (ADR 0033): the payloads, tags and writer, without a database or Datadog."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from harbor import cost_telemetry
from harbor.cost import load_budget
from harbor.cost_kpi import EpochCost, attempt_bucket, model_tag, percentile, size_band
from harbor.cost_telemetry import (
    ORDER_GAUGES,
    Config,
    HttpWriter,
    Sender,
    call_metrics,
    distribution_payload,
    gauges_payload,
    spans_payload,
)

CFG = Config(env="test", version="1.2.3")
T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
EMISSION = {"case_id": "6f1c0b8e-0000-4000-8000-000000000001", "cost_usd": Decimal("0.001234"), "created_at": T0,
            "outcome": "draft", "format": "pdf", "customer": "CUS-1001", "model": "claude-haiku-5-5",
            "attempt_count": "1", "size_band": "reference"}
USAGE = {"input_tokens": 253, "cache_write_5m_tokens": 3090, "cache_write_1h_tokens": 0, "cache_read_tokens": 0,
         "output_tokens": 2066}


def call(**over) -> dict:
    row = {"id": 7, "attempt": 1, "model": "claude-haiku-5-5", "effort": "medium", "result": "ok",
           "stop_reason": "end_turn", "state": "settled", "usage": USAGE, "latency_s": Decimal("8.31"),
           "billing_unknown": False, "detail": None, "price_table_version": "2026-12-08",
           "budget_version": "0.2-spike", "created_at": T0, "settled_at": T0}
    return row | over


def test_call_metrics_count_the_whole_prompt_and_name_cache_tokens():
    assert call_metrics(USAGE) == {"input_tokens": 3343.0, "output_tokens": 2066.0, "total_tokens": 5409.0,
                                   "cache_read_input_tokens": 0.0, "cache_write_input_tokens": 3090.0}
    assert call_metrics(None) == {}


def test_spans_carry_tokens_and_codes_never_content_or_cost():
    detail = "schema: 1 errors at header.po_number (string_type)"
    body = spans_payload(EMISSION, [call(), call(id=8, attempt=2, result="malformed", detail=detail)], CFG)
    attrs = body["data"]["attributes"]
    assert attrs["ml_app"] == "order-intake"
    assert {"version:1.2.3", "env:test", "service:order-intake-desk", "run_outcome:draft"} <= set(attrs["tags"])
    root, *llm = attrs["spans"]
    assert root["meta"] == {"kind": "workflow"} and root["parent_id"] == "undefined"
    for span in llm:
        assert set(span["meta"]) == {"kind", "model_name", "model_provider"}   # no input, output or metadata
        assert "estimated_cost_usd" not in span["metrics"] and span["parent_id"] == root["span_id"]
    assert "header.po_number" not in json.dumps(body)   # `detail` is never sent, even when value-free
    assert [s["status"] for s in llm] == ["ok", "error"]


def test_a_billing_unknown_call_is_sent_without_tokens():
    marker = "APITimeoutError (billing unknown: charged at worst case)"
    for row in (call(billing_unknown=True, usage=None), call(detail=marker, usage=None)):
        [_, span] = spans_payload(EMISSION, [row], CFG)["data"]["attributes"]["spans"]
        assert "billing_unknown:true" in span["tags"] and span["metrics"] == {}


def test_the_distribution_point_is_the_recorded_cost_with_closed_tags():
    [series] = distribution_payload(EMISSION, CFG)["series"]
    assert series["metric"] == "order_intake.intake.cost_usd"
    assert series["points"] == [[int(T0.timestamp()), [0.001234]]]
    assert set(series["tags"]) == {"service:order-intake-desk", "env:test", "outcome:draft", "format:pdf",
                                   "customer:CUS-1001", "model:claude-haiku-5-5", "attempt_count:1",
                                   "size_band:reference"}
    assert not any(t.startswith(("case_id:", "version:")) for t in series["tags"])   # unbounded: spans only


def test_gauges_send_no_ratio_until_an_order_is_confirmed():
    none = gauges_payload(EpochCost(3, Decimal("0.02"), 0), CFG, 1)["series"]
    assert [s["metric"] for s in none] == list(ORDER_GAUGES[:2])
    two = {s["metric"]: s for s in gauges_payload(EpochCost(3, Decimal("0.02"), 2), CFG, 1)["series"]}
    assert two[ORDER_GAUGES[2]]["points"] == [{"timestamp": 1, "value": 0.01}]
    assert two[ORDER_GAUGES[2]]["type"] == 3 and "dataset_epoch:3" in two[ORDER_GAUGES[2]]["tags"]


def test_tags_are_bounded():
    assert [attempt_bucket(n) for n in (0, 1, 2, 3, 8)] == ["0", "1", "2", "3_plus", "3_plus"]
    assert model_tag(()) == "none" and model_tag(("a",)) == "a" and model_tag(("a", "b")) == "mixed"
    budget = load_budget()
    assert size_band(budget, 5, 10) == "reference"
    assert size_band(budget, 6, 1) == size_band(budget, 1, 11) == "scaled"


def test_percentile_is_nearest_rank():
    values = [Decimal(n) for n in range(1, 21)]
    assert (percentile(values, 50), percentile(values, 95), percentile(values, 100)) == (10, 19, 20)
    assert percentile([], 50) is None


def test_the_http_writer_posts_with_the_key_and_raises_on_failure():
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers["DD-API-KEY"]))
        return httpx.Response(202 if "distribution" in str(request.url) else 500)

    writer = HttpWriter("k", site="datadoghq.eu", transport=httpx.MockTransport(handler))
    writer.send("distribution", {"series": []})
    with pytest.raises(httpx.HTTPStatusError):
        writer.send("spans", {})
    assert seen == [("https://api.datadoghq.eu/api/v1/distribution_points", "k"),
                    ("https://api.datadoghq.eu/api/intake/llm-obs/v1/trace/spans", "k")]


def test_no_api_key_means_no_writer(monkeypatch):
    monkeypatch.delenv("DD_API_KEY", raising=False)
    assert cost_telemetry.writer_from_env() is None


def test_the_version_is_never_empty(monkeypatch):
    monkeypatch.delenv("DD_VERSION", raising=False)
    assert Config.from_env().version == cost_telemetry.package_version() != ""


def test_notify_never_blocks_when_the_queue_is_full(monkeypatch):
    monkeypatch.setattr(cost_telemetry, "QUEUE_SIZE", 1)
    sender = Sender("postgresql://unused", None, CFG)   # never started: nothing drains the queue
    sender.notify("a")
    sender.notify("b")   # full: dropped and logged, left for flush
    assert sender.queue.qsize() == 1


def test_every_span_has_a_positive_duration():
    """Datadog's intake answers 400 to a zero-duration span (found on the first replay)."""
    for rows in ([], [call(latency_s=None)], [call(latency_s=Decimal("0"))], [call()]):
        spans = spans_payload(EMISSION, rows, CFG)["data"]["attributes"]["spans"]
        assert all(s["duration"] > 0 for s in spans)
        assert spans[0]["duration"] >= max((s["duration"] for s in spans[1:]), default=1)
