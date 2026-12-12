"""AT-35 (RC1-775, ADR 0032): source content never reaches an operational surface; authorized case data still holds it.

Each test plants a fresh canary in every free-text field of a source document (buyer name, ship-to, line
descriptions, a notes line), in the PO number and, for uploads, in the filename. It then drives the real pipeline:
the API through a real uvicorn server (so request and server error logs are real), extraction through the real model
SDK on a mock transport (no spend; the SDK's own logging runs), validation, corrections, approval and submission
against the in-process sandbox, plus the failure paths. Every surface in surfaces.py is checked by name.

xdist-safe: a canary per test, the session's own databases, the server on an ephemeral port, log levels restored.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import json
import secrets
import threading
import time
import uuid
from pathlib import Path

import anthropic
import httpx
import httpx2
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient

from harbor import approval as approval_module
from harbor import worker as worker_module
from harbor.api.app import create_app
from harbor.erp import ErpAdapter
from harbor.parsing import RejectedInput
from harbor.storage import ObjectStore
from harbor.submission import NotBuildable
from harbor.worker import work_one
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.telemetry.columns import AUTHORIZED
from tests.integration.telemetry.surfaces import (
    CaseResponses,
    DatadogSurface,
    ErrorBodies,
    LogLevels,
    Probe,
    Responses,
    StaleRevisionDiffs,
    database_surfaces,
    datadog_surfaces,
    log_surfaces,
)
from tests.integration.test_approval import body_from, preview
from tests.integration.test_corrections import NOTE, SHIP, accept_paper, ready, validate_next
from tests.integration.test_sandbox_erp import API, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import Scripted, go
from tests.integration.test_submit_worker import SandboxLive, erp, fresh_dataset, intent_of  # noqa: F401
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue  # noqa: F401  (autouse fixture)
from tests.test_extraction import F, ev, payload

REPO = Path(__file__).resolve().parent.parent.parent.parent
PDF = REPO / "fixtures" / "LF-01" / "WM-PO-24-0187.pdf"
ROLES = ("reviewer", "approver")
TRAP: dict = {}   # the module server's test hook: a test may set TRAP["fn"] to fail inside a request


def _hook(point):
    if TRAP.get("fn"):
        TRAP["fn"](point)


# --- the document ---------------------------------------------------------------------------------------------------

def new_canary() -> str:
    return "ZQX" + secrets.token_hex(11).upper()[:21]


def document(c: str) -> str:
    return (f"Whitlock & Marsh LLP {c}\nAccount: WM-20417\nPO Number: {c}\nShip to: {SHIP} Attn {c}\n"
            f"2 box blue pens {c} @ 9.60\n2 carton PAP-1001 @ 50.00\nNotes: call {c} before delivery\n"
            f"Intake reference {uuid.uuid4()}\n")


def extraction(c: str) -> dict:
    def p(value, seg, quote=None):
        return F("present", value, [ev(seg, quote or value)])
    body = payload()
    body["instructions_in_document"] = []
    body["header"]["buyer_name"] = p(f"Whitlock & Marsh LLP {c}", "a1.l1")
    body["header"]["buyer_account"] = p("WM-20417", "a1.l2", "Account: WM-20417")
    body["header"]["po_number"] = p(c, "a1.l3", f"PO Number: {c}")
    body["header"]["ship_to"] = p(f"{SHIP} Attn {c}", "a1.l4", f"Ship to: {SHIP} Attn {c}")
    blank = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    q1, q2 = f"2 box blue pens {c} @ 9.60", "2 carton PAP-1001 @ 50.00"
    pens = {**blank, "description": p(f"blue pens {c}", "a1.l5", q1), "quantity": p("2", "a1.l5", q1),
            "unit": p("box", "a1.l5", q1), "unit_price": p("9.60", "a1.l5", q1)}
    paper = {**blank, "item_code": p("PAP-1001", "a1.l6", q2), "quantity": p("2", "a1.l6", q2),
             "unit": p("carton", "a1.l6", q2), "unit_price": p("50.00", "a1.l6", q2)}
    body["lines"] = [pens, paper]
    return body


# --- the model: the real SDK on a mock transport --------------------------------------------------------------------

def message(text: str | None, stop: str = "end_turn") -> tuple[int, dict]:
    content = [] if text is None else [{"type": "text", "text": text}]
    return 200, {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                 "content": content, "stop_reason": stop, "stop_sequence": None,
                 "usage": {"input_tokens": 500, "output_tokens": 2000, "cache_creation_input_tokens": 3000,
                           "cache_read_input_tokens": 0}}


def model(*answers: tuple[int, dict]) -> anthropic.Anthropic:
    """Answers messages.create in order (the last repeats); count_tokens always fits."""
    script = list(answers)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 3500})
        status, body = script.pop(0) if len(script) > 1 else script[0]
        return httpx2.Response(status, json=body, headers={"request-id": "req_test"})

    return anthropic.Anthropic(api_key="test-key", base_url="http://model.test", max_retries=0,
                               http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def extract(settings, client) -> None:
    assert work_one(settings, ObjectStore(settings), client, BUDGET, SNAPSHOT)


# --- the server, the client and the probe ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def server(settings):
    """The API under uvicorn with its default (production) log configuration, on an ephemeral port."""
    app = create_app(dataclasses.replace(settings, dev_roles=ROLES), ObjectStore(settings), hook=_hook)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not srv.started:
        assert time.monotonic() < deadline and thread.is_alive(), "server did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}"
    srv.should_exit = True
    thread.join(10)


@pytest.fixture
def canary():
    return new_canary()


@pytest.fixture
def responses():
    return Responses()


@pytest.fixture
def api(server, responses):
    with httpx.Client(base_url=server, headers={"Origin": server}, timeout=30,
                      event_hooks={"response": [responses.hook]}) as c:
        yield c


@pytest.fixture
def probe(settings, responses):
    """Every surface, with every logger at DEBUG for the test. Yields (probe, capture)."""
    TRAP.clear()
    with LogLevels() as capture:
        surfaces = [*log_surfaces(capture), ErrorBodies(responses), *database_surfaces(settings.database_url),
                    CaseResponses(responses), StaleRevisionDiffs(responses), *datadog_surfaces(settings.database_url)]
        yield Probe(surfaces)
    TRAP.clear()


@pytest.fixture
def anonymous(settings):
    """The same database and store, served without any identity: every API call must answer 401."""
    return TestClient(create_app(dataclasses.replace(settings, auth_mode=""), ObjectStore(settings)),
                      headers=SAME_ORIGIN)


def paste(api, c: str) -> str:
    r = api.post("/api/intakes/paste", json={"text": document(c)}, headers={"Idempotency-Key": f"t-{uuid.uuid4()}"})
    assert r.status_code == 201, r.text
    return r.json()["case"]["case_id"]


def artifact(api, case_id) -> str:
    return api.get(f"/api/cases/{case_id}").json()["case"]["artifacts"][0]["sha256"]


def drafted(api, settings, c) -> str:
    case_id = paste(api, c)
    extract(settings, model(message(json.dumps(extraction(c)))))
    return case_id


def correct(api, case_id, revision, corrections):
    return api.post(f"/api/cases/{case_id}/revisions", json={"revision": revision, "corrections": corrections})


def approvable(api, settings, case_id, c, live) -> None:
    """Validate, pick the pens quoting the source (the canary reaches the revision's basis), accept the paper price."""
    validate_next(settings, live)
    pick = {"kind": "select_product", "line": 1, "sku": "PEN-2001", "reason": "the buyer's usual blue pens",
            "evidence": [{"artifact": artifact(api, case_id), "segment": "a1.l5", "quote": f"blue pens {c}"}]}
    assert correct(api, case_id, 1, [pick]).status_code == 201
    validate_next(settings, live)
    assert correct(api, case_id, 2, [accept_paper()]).status_code == 201
    validate_next(settings, live)
    assert ready(settings, case_id, 3).ready


def approved(api, settings, erp, c) -> tuple[str, dict]:
    case_id = drafted(api, settings, c)
    approvable(api, settings, case_id, c, SandboxLive(erp))
    r = api.post(f"/api/cases/{case_id}/approve", json=body_from(preview(api, case_id)))
    assert r.status_code == 201, r.text
    return case_id, intent_of(settings, case_id)


def authorized_reads(case_id, intent_id=None, sha=None) -> list[tuple[str, str]]:
    reads = [("GET", f"/api/cases/{case_id}"), ("GET", f"/api/cases/{case_id}/evidence"),
             ("GET", f"/api/cases/{case_id}/sources"), ("GET", f"/api/cases/{case_id}/timeline"),
             ("GET", f"/api/cases/{case_id}/approval")]
    if sha:
        reads.append(("POST", f"/api/cases/{case_id}/originals/{sha}/link"))
    if intent_id:
        reads.append(("GET", f"/api/submissions/{intent_id}/conflicts"))
    return reads


def assert_authorized_needs_auth(anonymous, reads, c) -> None:
    for method, path in reads:
        r = anonymous.request(method, path)
        assert r.status_code == 401, (method, path, r.status_code)
        assert c.casefold() not in r.text.casefold()
    r = anonymous.post("/api/intakes/paste", json={"text": document(c)}, headers={"Idempotency-Key": "anon-12345"})
    assert r.status_code == 401 and c.casefold() not in r.text.casefold()


def read_all(api, case_id, intent_id=None) -> None:
    """Read every authorized view, so the probe sees what each one holds."""
    for method, path in authorized_reads(case_id, intent_id):
        assert api.request(method, path).status_code == 200, path


# --- the happy path -------------------------------------------------------------------------------------------------

def test_a_submitted_order_keeps_the_canary_in_case_data_only(api, settings, sandbox, erp, probe, canary, anonymous):
    case_id, intent = approved(api, settings, erp, canary)
    assert go(settings, erp).action == "submitted"
    sha = artifact(api, case_id)
    read_all(api, case_id, intent["id"])
    link = api.post(f"/api/cases/{case_id}/originals/{sha}/link")
    assert link.status_code == 200

    authorized = probe.assert_clean(canary)
    stored = {h.where.split(" ")[0] for h in authorized if h.surface == "stored evidence"}
    assert {"parsed_documents.document", "extraction_results.draft", "extraction_results.raw_output",
            "revisions.payload", "case_identities.po_original", "case_identities.po_normalized",
            "submission_intents.command", "submission_attempt_outcomes.response"} <= stored
    assert stored <= set(AUTHORIZED)
    answered = {h.where.split(" ")[1] for h in authorized if h.surface == "case responses"}
    for path in (f"/api/cases/{case_id}", f"/api/cases/{case_id}/evidence", f"/api/cases/{case_id}/sources",
                 f"/api/cases/{case_id}/approval"):
        assert path in answered, path
    assert_authorized_needs_auth(anonymous, authorized_reads(case_id, intent["id"], sha), canary)


# --- intake failures ------------------------------------------------------------------------------------------------

def test_uploads_keep_the_filename_out_of_diagnostics(api, settings, probe, canary, anonymous):
    key = {"Idempotency-Key": f"u-{uuid.uuid4()}"}
    name = f"{canary} Whitlock PO.pdf"
    refused = [
        api.post("/api/intakes", files={"file": (name, f"From: buyer\n{canary}".encode(), "message/rfc822")},
                 headers={"Idempotency-Key": f"u-{uuid.uuid4()}"}),
        api.post("/api/intakes", files={"file": (name, f"%PDF-1.7 broken {canary}".encode(), "application/pdf")},
                 headers={"Idempotency-Key": f"u-{uuid.uuid4()}"}),
    ]
    assert [r.status_code for r in refused] == [415, 422]
    ok = api.post("/api/intakes", files={"file": (name, PDF.read_bytes(), "application/pdf")}, headers=key)
    assert ok.status_code in (200, 201), ok.text
    case_id = ok.json()["case"]["case_id"]
    read_all(api, case_id)

    authorized = probe.assert_clean(canary)
    stored = {h.where.split(" ")[0] for h in authorized if h.surface == "stored evidence"}
    assert {"case_artifacts.filename", "deliveries.filename"} <= stored
    assert_authorized_needs_auth(anonymous, authorized_reads(case_id), canary)


def test_invalid_requests_answer_where_and_what_kind_never_the_value(api, settings, probe, canary):
    missing = api.post("/api/intakes/paste", json={"txt": document(canary)},
                       headers={"Idempotency-Key": f"v-{uuid.uuid4()}"})
    wrong = api.post(f"/api/cases/{uuid.uuid4()}/revisions", json={"revision": canary, "corrections": canary})
    extra = api.post(f"/api/cases/{uuid.uuid4()}/approve", json={canary.lower(): 1})
    probe.assert_clean(canary)
    for r in (missing, wrong, extra):
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "INVALID_REQUEST" and r.json()["error"]["fields"]
    assert {"loc": ["body", "text"], "type": "missing"} in missing.json()["error"]["fields"]


def test_a_forced_database_error_escaping_a_handler_logs_no_values(api, settings, probe, canary):
    """A unique violation whose DETAIL names the canary escapes the intake handler: 500, and the server's error log
    carries the class, SQLSTATE and frames only."""
    caught = {}

    def violate(point):
        TRAP.clear()
        with psycopg.connect(settings.database_url) as conn:
            conn.execute("CREATE TEMP TABLE canary_keys (k text PRIMARY KEY)")
            conn.execute("INSERT INTO canary_keys VALUES (%s)", (canary,))
            try:
                conn.execute("INSERT INTO canary_keys VALUES (%s)", (canary,))
            except psycopg.errors.UniqueViolation as exc:
                caught["text"] = str(exc)
                raise

    TRAP["fn"] = violate
    r = api.post("/api/intakes/paste", json={"text": document(canary)},
                 headers={"Idempotency-Key": f"x-{uuid.uuid4()}"})
    assert r.status_code == 500
    assert canary.casefold() in caught["text"].casefold()          # the exception itself did carry the value
    errors = next(s for s in probe.surfaces if s.name == "server error logs")
    deadline = time.monotonic() + 10
    while not any("Exception in ASGI application" in t for _, t in errors.collect()):   # logged after the 500 is sent
        assert time.monotonic() < deadline, "the server never logged the exception"
        time.sleep(0.02)
    authorized = probe.assert_clean(canary)
    assert any("sqlstate=23505" in t for _, t in errors.collect())
    assert not [h for h in authorized if h.surface == "error response bodies"]


def test_a_stored_original_that_no_longer_parses_is_logged_by_code(api, settings, probe, canary, monkeypatch):
    paste(api, canary)

    def broken(data, artifact_id="a1"):
        raise RejectedInput("FORMULA_IN_REQUIRED_COLUMN", f"formula in {canary}!A1")
    monkeypatch.setattr(worker_module, "parse_text", broken)
    extract(settings, model(message(None, "refusal")))
    probe.assert_clean(canary)
    logged = [t for s in probe.surfaces if s.name == "application logs" for _, t in s.collect()]
    assert any("no longer parses: FORMULA_IN_REQUIRED_COLUMN" in t for t in logged)


# --- extraction failures --------------------------------------------------------------------------------------------

def malformed(c: str) -> str:
    body = extraction(c)
    body["header"]["buyer_name"]["status"] = c              # the model echoes document text into the wrong place
    body["header"][c] = F()                                 # and invents a key from it
    return json.dumps(body)


@pytest.mark.parametrize("answer", ["refusal", "malformed", "provider_error"])
def test_extraction_failures_record_no_values(api, settings, probe, canary, anonymous, answer):
    case_id = paste(api, canary)
    if answer == "refusal":
        client = model(message(None, "refusal"))
    elif answer == "malformed":
        client = model(message(malformed(canary)))
    else:
        client = model((400, {"type": "error", "error": {"type": "invalid_request_error",
                                                          "message": f"messages.0: text near '{canary}' is invalid"}}))
    extract(settings, client)
    read_all(api, case_id)
    probe.assert_clean(canary)

    with psycopg.connect(settings.database_url) as conn:
        details = [r[0] for r in conn.execute("SELECT detail FROM model_calls WHERE case_id = %s ORDER BY id",
                                              (case_id,))]
    if answer == "malformed":
        assert details and all(d.startswith("schema: ") and "header.buyer_name.status (literal_error)" in d
                               and "header.<key> (extra_forbidden)" in d for d in details)
    if answer == "provider_error":
        assert details == ["BadRequestError status=400 request_id=req_test"]
    assert_authorized_needs_auth(anonymous, authorized_reads(case_id), canary)


def timing_out() -> anthropic.Anthropic:
    """Counts fit; the send times out after it may have been processed (billing unknown)."""
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 3500})
        raise httpx2.ReadTimeout("timed out", request=request)

    return anthropic.Anthropic(api_key="test-key", base_url="http://model.test", max_retries=0,
                               http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def test_cost_telemetry_sends_no_source_content(api, settings, probe, canary):
    """RC1-754 (ADR 0033 section 8): a billing-unknown timeout, a resume, a reservation left unsettled and a retry
    after malformed output, with the canary in every field. Every Datadog surface stays clean, and is not empty."""
    case_id = paste(api, canary)
    extract(settings, timing_out())
    assert api.post(f"/api/cases/{case_id}/resume").status_code == 202
    with psycopg.connect(settings.database_url) as conn:   # a worker that died after reserving
        conn.execute(
            "INSERT INTO model_calls (case_id, job_id, fencing_token, call, state, attempt, model, effort, max_tokens, "
            "prompt_version, schema_version, parser_version, input_hash, budget_version, price_table_version, "
            "counted_prompt_tokens, worst_case_usd) SELECT %s, id, 0, 'extraction', 'reserved', 1, "
            "'claude-haiku-5-5', 'medium', 9600, 'p', 's', 'r', %s, 'b', 't', 3500, 0.0055 FROM jobs "
            "WHERE case_id = %s", (case_id, "0" * 64, case_id))
    extract(settings, model(message(malformed(canary)), message(json.dumps(extraction(canary)))))
    probe.assert_clean(canary)

    [capture] = {s.capture for s in probe.surfaces if isinstance(s, DatadogSurface)}
    mine = [s for b in capture.payloads("spans") for s in b["data"]["attributes"]["spans"]
            if f"case_id:{case_id}" in s["tags"]]
    assert [s["meta"]["kind"] for s in mine] == ["workflow", "llm", "llm", "llm"]   # timeout, malformed, ok
    assert all(set(s["meta"]) <= {"kind", "model_name", "model_provider"} for s in mine)
    assert ["billing_unknown:true" in s["tags"] for s in mine[1:]] == [True, False, False]
    points = [series for b in capture.payloads("distribution") for series in b["series"]]
    assert any("attempt_count:3_plus" in series["tags"] for series in points)   # not vacuous; no case_id by design


# --- review failures ------------------------------------------------------------------------------------------------

def test_refused_corrections_and_a_stale_save_name_fields_not_values(api, settings, sandbox, erp, probe, canary):
    case_id = drafted(api, settings, canary)
    validate_next(settings, SandboxLive(erp))
    bad = [{"kind": "set_field", "basis": "transcription", "line": 1, "field": "quantity", "value": canary,
            "reason": "as written", "evidence": NOTE},
           {"kind": "select_product", "line": 1, "sku": canary, "reason": "the buyer's code", "evidence": NOTE}]
    for item in bad:
        r = correct(api, case_id, 1, [item])
        assert r.status_code == 422, r.text
    # A stale save gets the current revision's diff: the one authorized refusal (ADR 0032 Q1).
    pick = {"kind": "select_product", "line": 1, "sku": "PEN-2001", "reason": "usual pens",
            "evidence": [{"artifact": artifact(api, case_id), "segment": "a1.l5", "quote": f"blue pens {canary}"}]}
    assert correct(api, case_id, 1, [pick]).status_code == 201
    stale = correct(api, case_id, 1, [accept_paper()])
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "STALE_REVISION"
    probe.assert_clean(canary)


def test_an_unbuildable_approval_is_refused_with_a_count_not_the_problems(api, settings, sandbox, erp, probe, canary,
                                                                          monkeypatch):
    case_id = drafted(api, settings, canary)
    approvable(api, settings, case_id, canary, SandboxLive(erp))
    body = body_from(preview(api, case_id))

    def unbuildable(*args, **kwargs):
        raise NotBuildable("ORDER_INCOMPLETE", [f"line 1: quantity {canary!r} is not a positive decimal"])
    monkeypatch.setattr(approval_module, "build_business", unbuildable)
    r = api.post(f"/api/cases/{case_id}/approve", json=body)
    assert r.status_code == 422 and r.json()["error"]["problem_count"] == 1, r.text
    probe.assert_clean(canary)


# --- submission failures --------------------------------------------------------------------------------------------

def echo(status: int, c: str, intent: dict, **extra) -> tuple[int, bytes]:
    """A destination error that repeats the payload and the bad value, as many real ERPs do."""
    return status, json.dumps({"error": {"code": "BAD_SHIP_TO", "message": f"ship_to 'Attn {c}' is not deliverable"},
                               "request": intent["command"], **extra}).encode()


class TimingOut(ErpAdapter):
    def __init__(self):
        def timeout(request):
            raise httpx.ReadTimeout("read timed out", request=request)
        super().__init__("http://sandbox", API, client=httpx.Client(base_url="http://sandbox",
                                                                    transport=httpx.MockTransport(timeout)))


@pytest.mark.parametrize("answer", ["409", "422", "400", "503", "timeout"])
def test_destination_errors_are_evidence_not_diagnostics(api, settings, sandbox, erp, probe, canary, anonymous,
                                                         answer):
    case_id, intent = approved(api, settings, erp, canary)
    if answer == "timeout":
        adapter = TimingOut()
    else:
        status = int(answer)
        extra = {"rejected": True} if status == 422 else {}           # a rejection without the no-create guarantees
        adapter = Scripted(sandbox, sends=[echo(status, canary, intent, **extra)])
    result = go(settings, adapter)
    assert result is not None and result.action in ("held", "retry_scheduled", "exhausted"), result
    read_all(api, case_id, intent["id"])

    authorized = probe.assert_clean(canary)
    stored = {h.where.split(" ")[0] for h in authorized if h.surface == "stored evidence"}
    if answer != "timeout":
        assert "submission_attempt_outcomes.response" in stored
    assert_authorized_needs_auth(anonymous, authorized_reads(case_id, intent["id"]), canary)
