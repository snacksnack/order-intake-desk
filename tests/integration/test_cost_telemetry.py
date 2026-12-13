"""RC1-754 (ADR 0033): cost per intake, from the app's record and as emitted to Datadog, case by case.

Real Postgres and S3, a stubbed model transport (no spend), and test writers in place of Datadog. Every check
compares three things: an independent sum over `model_calls`, the KPI (harbor.cost_kpi), and what the sender emits.
"""

import threading
import uuid
from decimal import Decimal

import anthropic
import httpx
import httpx2

from harbor import cost_telemetry
from harbor.cost_kpi import intake_cost
from harbor.cost_telemetry import Config, HttpWriter, Sender, flush, send_case, unsent
from harbor.db import connect
from harbor.worker import work_one
from tests.integration.test_worker import (  # noqa: F401  (empty_queue is an autouse fixture)
    BUDGET,
    SNAPSHOT,
    calls,
    empty_queue,
    overloaded,
    paste,
    stub,
)
from tests.test_extraction import payload, response

CFG = Config(env="test", version="0.1.0-test")


class Capture:
    """A writer that keeps every payload it is handed."""

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []

    def send(self, kind: str, body: dict) -> None:
        self.sent.append((kind, body))

    def of(self, kind: str) -> list[dict]:
        return [b for k, b in self.sent if k == kind]


class Raising:
    def send(self, kind, body):
        raise ConnectionError("datadog is down")


EXTRACT_JOB_ID = "SELECT id FROM jobs WHERE case_id = %s AND kind = 'extract'"


def independent_cost(settings, case_id) -> Decimal:
    """Not harbor.cost_kpi: the guard's own definition, straight from the rows."""
    with connect(settings.database_url) as conn:
        return Decimal(conn.execute("SELECT coalesce(sum(coalesce(cost_usd, worst_case_usd)), 0) AS s "
                                    "FROM model_calls WHERE case_id = %s", (case_id,)).fetchone()["s"])


def emission(settings, case_id) -> dict | None:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM cost_emissions WHERE case_id = %s", (case_id,)).fetchone()


def emitted(settings, case_id) -> Capture:
    capture = Capture()
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        assert send_case(conn, case_id, capture, CFG) == "sent"
    return capture


def point(capture: Capture) -> tuple[Decimal, set[str]]:
    [series] = capture.of("distribution")[0]["series"]
    [[_, [value]]] = series["points"]
    return Decimal(str(value)), set(series["tags"])


def llm_spans(capture: Capture) -> list[dict]:
    return [s for s in capture.of("spans")[0]["data"]["attributes"]["spans"] if s["meta"]["kind"] == "llm"]


def assert_matches(settings, case_id) -> tuple[dict, Capture]:
    """The record, the KPI, the outbox row and the emitted point agree to the micro-dollar."""
    record = independent_cost(settings, case_id)
    with connect(settings.database_url) as conn:
        kpi = intake_cost(conn, case_id)
    row = emission(settings, case_id)
    capture = emitted(settings, case_id)
    value, _ = point(capture)
    assert kpi.cost_usd == record == row["cost_usd"], (kpi, record, row["cost_usd"])
    assert value == record.quantize(Decimal("0.000001"))
    return row, capture


# --- case by case ---------------------------------------------------------------------------------------------------

def test_a_draft_emits_its_cost_once_and_the_point_matches_the_record(client, settings, store):
    case_id = paste(client)
    assert work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    row, capture = assert_matches(settings, case_id)
    assert row["outcome"] == "draft" and row["calls_sent"] == 1 and row["attempt_count"] == "1"
    assert row["model"] == "claude-haiku-5-5" and row["format"] == "paste" and row["size_band"] == "reference"
    assert row["customer"] in ("unresolved", "none") or row["customer"].startswith("CUS-")
    _, tags = point(capture)
    assert {"outcome:draft", "format:paste", "attempt_count:1", "model:claude-haiku-5-5", "env:test"} <= tags
    [span] = llm_spans(capture)
    [call] = calls(settings, case_id)
    assert call["thinking_tokens"] == 800 and call["billing_unknown"] is False
    assert span["metrics"] == {"input_tokens": 3500.0, "output_tokens": 2000.0, "total_tokens": 5500.0,
                               "cache_read_input_tokens": 0.0, "cache_write_input_tokens": 3000.0}
    assert "estimated_cost_usd" not in span["metrics"]   # Datadog prices tokens itself (ADR 0033 section 2)


def test_a_retry_counts_both_attempts(client, settings, store):
    case_id = paste(client)
    assert work_one(settings, store, stub(response("not json"), response(payload())), BUDGET, SNAPSHOT)
    row, capture = assert_matches(settings, case_id)
    assert row["calls_sent"] == 2 and row["attempt_count"] == "2"
    assert [s["status"] for s in llm_spans(capture)] == ["error", "ok"]


def test_a_resumed_case_is_emitted_once_with_every_call(client, settings, store):
    case_id = paste(client)
    work_one(settings, store, stub(overloaded()), BUDGET, SNAPSHOT)
    assert emission(settings, case_id) is None   # a technical hold is resumable: not final, not emitted
    assert client.post(f"/api/cases/{case_id}/resume").status_code == 202
    work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    row, capture = assert_matches(settings, case_id)
    assert row["calls_sent"] == 2 and len(llm_spans(capture)) == 2
    with connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM cost_emissions WHERE case_id = %s",
                            (case_id,)).fetchone()["n"] == 1


def test_a_billing_unknown_timeout_is_charged_at_worst_case_and_sent_without_tokens(client, settings, store):
    case_id = paste(client)
    work_one(settings, store, stub(anthropic.APITimeoutError(request=httpx2.Request("POST", "x"))), BUDGET, SNAPSHOT)
    assert client.post(f"/api/cases/{case_id}/resume").status_code == 202
    work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    timeout, ok = calls(settings, case_id)
    assert timeout["billing_unknown"] is True and timeout["cost_usd"] == timeout["worst_case_usd"] > 0
    row, capture = assert_matches(settings, case_id)
    assert row["billing_unknown_usd"] == timeout["worst_case_usd"]
    unknown, sent = llm_spans(capture)
    assert "billing_unknown:true" in unknown["tags"] and unknown["metrics"] == {}
    assert "billing_unknown:false" in sent["tags"] and sent["metrics"]["output_tokens"] == 2000.0


def test_a_reserved_but_unsettled_row_counts_at_worst_case_and_is_not_a_span(client, settings, store):
    case_id = paste(client)
    with connect(settings.database_url) as conn:   # a worker that crashed after reserving (worker.py SpendGate)
        job_id = conn.execute(EXTRACT_JOB_ID, (case_id,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO model_calls (case_id, job_id, fencing_token, call, state, attempt, model, effort, "
            "max_tokens, prompt_version, schema_version, parser_version, input_hash, budget_version, "
            "price_table_version, counted_prompt_tokens, worst_case_usd) VALUES (%s, %s, 0, 'extraction', "
            "'reserved', 1, 'claude-haiku-5-5', 'medium', 9600, 'p', 's', 'r', %s, 'b', 't', 3500, 0.0055)",
            (case_id, job_id, "0" * 64))
    work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    row, capture = assert_matches(settings, case_id)
    assert row["unsettled_reserved_usd"] == Decimal("0.0055")
    assert row["cost_usd"] == row["settled_usd"] + Decimal("0.0055")
    assert len(llm_spans(capture)) == 1   # the reservation measured nothing: no span, counted by the app


def test_an_over_budget_case_is_emitted_with_no_calls(client, settings, store):
    case_id = paste(client)
    with connect(settings.database_url) as conn:
        job_id = conn.execute(EXTRACT_JOB_ID, (case_id,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO model_calls (case_id, job_id, fencing_token, call, state, attempt, model, effort, "
            "max_tokens, prompt_version, schema_version, parser_version, input_hash, budget_version, "
            "price_table_version, worst_case_usd, cost_usd, result) VALUES (%s, %s, 0, 'extraction', 'settled', 1, "
            "'m', 'e', 1, 'p', 's', 'r', %s, 'b', 't', 0.245, 0.245, 'ok')", (case_id, job_id, "0" * 64))
    work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    row, _ = assert_matches(settings, case_id)
    assert row["outcome"] == "over_budget" and row["cost_usd"] == Decimal("0.245")


# --- Datadog failing changes nothing --------------------------------------------------------------------------------

def app_state(settings, case_id) -> dict:
    """Everything the app decides, without ids or times."""
    with connect(settings.database_url) as conn:
        case = conn.execute("SELECT status FROM cases WHERE id = %s", (case_id,)).fetchone()
        # A case also gets a validate job once its draft is ready: name the kind, or either row can come back.
        job = conn.execute("SELECT state, hold_reason, attempts FROM jobs WHERE case_id = %s AND kind = 'extract'",
                           (case_id,)).fetchone()
        rows = conn.execute("SELECT state, attempt, model, result, cost_usd, worst_case_usd, usage, billing_unknown, "
                            "thinking_tokens FROM model_calls WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()
        result = conn.execute("SELECT status, hold_reason, draft FROM extraction_results WHERE case_id = %s",
                              (case_id,)).fetchone()
        row = conn.execute("SELECT cost_usd, settled_usd, unsettled_reserved_usd, billing_unknown_usd, calls_sent, "
                           "outcome, model, attempt_count, size_band FROM cost_emissions WHERE case_id = %s",
                           (case_id,)).fetchone()
        kpi = intake_cost(conn, case_id)
    return {"case": case, "job": job, "calls": rows, "result": result, "emission": row,
            "kpi": (kpi.cost_usd, kpi.calls_sent)}


def run_with(client, settings, store, writer) -> tuple[dict, str]:
    """One retried extraction, then a synchronous send through `writer` (None: Datadog not configured)."""
    case_id = paste(client)
    assert work_one(settings, store, stub(response("not json"), response(payload())), BUDGET, SNAPSHOT,
                    notify=lambda cid: send_case_now(settings, cid, writer))
    return app_state(settings, case_id), case_id


def send_case_now(settings, case_id, writer) -> None:
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        send_case(conn, case_id, writer, CFG)


def sends(settings, case_id) -> list[tuple[str, str | None]]:
    with connect(settings.database_url) as conn:
        return [(r["result"], r["detail"]) for r in conn.execute(
            "SELECT result, detail FROM cost_emission_sends WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()]


def five_hundred() -> HttpWriter:
    return HttpWriter("test-key", transport=httpx.MockTransport(lambda request: httpx.Response(500)))


def test_a_datadog_failure_changes_nothing_in_the_app(client, settings, store):
    baseline, off = run_with(client, settings, store, None)
    assert sends(settings, off) == [("disabled", None)]
    for writer, expected in ((Raising(), ("failed", "ConnectionError")),
                             (five_hundred(), ("failed", "HTTPStatusError status=500")),
                             (Capture(), ("sent", None))):
        state, case_id = run_with(client, settings, store, writer)
        assert state == baseline, type(writer).__name__
        assert sends(settings, case_id) == [expected]


def test_a_hanging_datadog_never_holds_up_the_worker(client, settings, store):
    release = threading.Event()

    class Hanging:
        def send(self, kind, body):
            release.wait(30)

    sender = Sender(settings.database_url, Hanging(), CFG).start()
    try:
        first, second = paste(client), paste(client)
        for _ in range(2):
            assert work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT, notify=sender.notify)
        # Both outcomes committed while the sender was still stuck on the first send.
        assert app_state(settings, first)["case"]["status"] == "draft_ready"
        assert app_state(settings, second)["case"]["status"] == "draft_ready"
        assert sends(settings, first) == []
    finally:
        release.set()
        sender.stop()
    assert sends(settings, first) == [("sent", None)] and sends(settings, second) == [("sent", None)]


def test_flush_resends_what_failed_and_nothing_twice(client, settings, store):
    _, case_id = run_with(client, settings, store, Raising())
    capture = Capture()
    flush(settings.database_url, capture, CFG)
    assert sends(settings, case_id)[-1] == ("sent", None)
    assert any(f"case_id:{case_id}" in s["tags"] for b in capture.of("spans")
               for s in b["data"]["attributes"]["spans"])
    with connect(settings.database_url) as conn:
        assert case_id not in unsent(conn)


def test_an_emission_failure_never_fails_the_outcome(client, settings, store, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("bug in the KPI")

    monkeypatch.setattr(cost_telemetry.cost_kpi, "intake_tags", broken)
    case_id = paste(client)
    assert work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    state = app_state(settings, case_id)
    assert state["case"]["status"] == "draft_ready" and state["emission"] is None


def test_a_second_emission_for_a_case_is_ignored(client, settings, store):
    case_id = paste(client)
    work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    first = emission(settings, case_id)
    with connect(settings.database_url) as conn:
        assert cost_telemetry.record_emission(conn, BUDGET, case_id, "refused", 1, 0) is False
    assert emission(settings, case_id) == first


def test_unknown_case_has_nothing_to_send(settings):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        assert send_case(conn, str(uuid.uuid4()), Capture(), CFG) == "missing"
