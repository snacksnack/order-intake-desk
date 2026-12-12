"""Paid run P1 (RC1-754, ADR 0033 section 9; approved by Reid 2026-12-11 at a $0.50 cap). BILLED.

Collected only with HARBOR_PAID_RUN=1 (tests/conftest.py). The development cases go through the real application
path: intake (upload or paste), the worker with the real model client (Haiku 5.5, medium, as configured), the cost
outbox, the sender to Datadog (`service:dry-run`, `env:dev`, a `version` label unique to the run), validation against
the live sandbox, and approval and submission for every case that validates approvable without a reviewer.

- **warm:** the 4 development PDFs uploaded and 3 development emails pasted as text, back to back.
- **cold:** the 4 PDFs again, in a fresh dataset epoch, each more than 5 minutes after the previous call so the
  5-minute prompt cache has expired.

Every request passes the spend ledger first (`eval/results/cost/ledger.jsonl`, $0.50 total and per invocation): a
call whose worst case would cross it is refused before it is sent, and the run stops. Results go to
`eval/results/cost/p1-<label>.json` for scripts/cost_report.py and scripts/reconcile_costs.py.

    HARBOR_PAID_RUN=1 uv run pytest tests/integration/paid -q -s
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import email
import json
import os
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic
import pytest

from harbor.cost_kpi import epoch_cost, intake_cost
from harbor.cost_telemetry import Config, HttpWriter, call_metrics, send_case
from harbor.db import connect
from harbor.extraction.extract import _usage
from harbor.spend import SpendLedger
from harbor.storage import ObjectStore
from harbor.worker import CLIENT_TIMEOUT_S, work_one
from tests.integration.telemetry.test_canary import api, responses, server  # noqa: F401
from tests.integration.test_approval import body_from, preview
from tests.integration.test_corrections import ready, validate_next
from tests.integration.test_sandbox_erp import API, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import go
from tests.integration.test_submit_worker import SandboxLive, erp, fresh_dataset  # noqa: F401
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "fixtures"
OUT = ROOT / "eval" / "results" / "cost"
CAP = Decimal("0.50")
COLD_GAP_S = 330
PDFS = ("LF-01", "LF-02", "LF-03", "LF-04")
EMAILS = ("DG-01", "DG-02", "DG-03")   # DG-04 is two deliveries: its resend would be a repeat
# Development cases only. The first P1 sent held-out DG-05 by mistake (recorded in docs/cost-report.md);
# a case outside the dev manifest now stops the module before any call is made.
DEV = {c["case_id"] for c in json.loads((ROOT / "eval" / "manifests" / "dev.json").read_text())["cases"]}
if not set(PDFS + EMAILS) <= DEV:
    raise RuntimeError(f"P1 may only run development cases: {sorted(set(PDFS + EMAILS) - DEV)}")
# HARBOR_P1_RESUME=<label> reruns only the cases that label's results lack, into the same file.
RESUME = os.environ.get("HARBOR_P1_RESUME")
LABEL = RESUME or f"rc1-754-p1-{datetime.now(UTC):%Y%m%dT%H%M%S}"
SEGMENT = f"resume-{datetime.now(UTC):%H%M%S}" if RESUME else "first"
CFG = Config(env="dev", version=LABEL, service="dry-run")
RUN: dict = (json.loads((OUT / f"p1-{LABEL}.json").read_text()) if RESUME else
             {"label": LABEL, "service": CFG.service, "env": CFG.env, "cases": [], "epochs": {}})

pytestmark = pytest.mark.skipif(os.environ.get("HARBOR_PAID_RUN") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
                                reason="billed: runs only with HARBOR_PAID_RUN=1 and ANTHROPIC_API_KEY")


def todo(cases: tuple[str, ...], batch: str) -> list[str]:
    done = {c["case"] for c in RUN["cases"] if c["batch"] == batch}
    return [c for c in cases if c not in done]


class Facts(SandboxLive):
    """SandboxLive for any case: a customer the snapshot does not know has no prices (None), as in the app."""

    def fetch(self, customer_id, skus):
        f = SNAPSHOT.fetch(customer_id, skus)
        if f.prices is None:
            return dataclasses.replace(f, source="erp", detail={"dataset": self.dataset, "reference_version": "v1"})
        return super().fetch(customer_id, skus)


class SpendCapReached(Exception):
    """Raised before sending: the run stops rather than cross its approved cap."""


class Guarded:
    """The real client, with every send authorized by the spend ledger first and recorded after."""

    def __init__(self, ledger: SpendLedger):
        self.ledger, self.client, self.counted = ledger, anthropic.Anthropic(max_retries=0, timeout=CLIENT_TIMEOUT_S), 0
        self.messages = self

    def count_tokens(self, **kwargs):
        answer = self.client.messages.count_tokens(**kwargs)
        self.counted = answer.input_tokens
        return answer

    def create(self, **kwargs):
        worst = BUDGET.prices.request_worst_case(kwargs["model"], self.counted, kwargs["max_tokens"])
        if not self.ledger.authorize(worst):
            raise SpendCapReached(f"worst case ${worst} would cross the ${CAP} cap")
        resp = self.client.messages.create(**kwargs)
        self.ledger.record(BUDGET.prices.call_cost(kwargs["model"], _usage(resp.usage)), label=LABEL,
                           model=kwargs["model"])
        return resp


@pytest.fixture(scope="module")
def model():
    return Guarded(SpendLedger(OUT / "ledger.jsonl", CAP, CAP, label=LABEL))


@pytest.fixture(scope="module")
def writer():
    key = os.environ.get("DD_API_KEY")
    return HttpWriter(key, os.environ.get("DD_SITE") or "datadoghq.com", timeout=15) if key else None


def email_text(case: str) -> str:
    msg = email.message_from_bytes(next((FIXTURES / case).glob("*.eml")).read_bytes())
    part = next(p for p in msg.walk() if p.get_content_type() == "text/plain")
    return f"From: {msg['From']}\nSubject: {msg['Subject']}\n\n{part.get_payload(decode=True).decode()}"


def intake(api, case: str) -> str:
    key = {"Idempotency-Key": f"p1-{uuid.uuid4()}"}
    if case.startswith("LF"):
        pdf = next((FIXTURES / case).glob("*.pdf"))
        r = api.post("/api/intakes", files={"file": (pdf.name, pdf.read_bytes(), "application/pdf")}, headers=key)
    else:
        r = api.post("/api/intakes/paste", json={"text": email_text(case)}, headers=key)
    assert r.status_code in (200, 201), r.text
    return r.json()["case"]["case_id"]


def run_case(api, settings, erp, model, writer, case: str, batch: str) -> None:
    case_id = intake(api, case)
    assert work_one(settings, ObjectStore(settings), model, BUDGET, SNAPSHOT)
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        sent = send_case(conn, case_id, writer, CFG)
        status = conn.execute("SELECT status FROM cases WHERE id = %s", (case_id,)).fetchone()["status"]
    confirmed = False
    if status == "draft_ready":
        validate_next(settings, Facts(erp))
        if ready(settings, case_id, 1).ready:
            r = api.post(f"/api/cases/{case_id}/approve", json=body_from(preview(api, case_id)))
            confirmed = r.status_code == 201 and go(settings, erp).action == "submitted"
    with connect(settings.database_url) as conn:
        cost = intake_cost(conn, case_id)
        row = conn.execute("SELECT * FROM cost_emissions WHERE case_id = %s", (case_id,)).fetchone()
        calls = conn.execute("SELECT model, attempt, result, usage, cost_usd, worst_case_usd, thinking_tokens, "
                             "latency_s, billing_unknown FROM model_calls WHERE case_id = %s ORDER BY id",
                             (case_id,)).fetchall()
        epoch = conn.execute("SELECT dataset_epoch FROM cases WHERE id = %s", (case_id,)).fetchone()["dataset_epoch"]
        e = epoch_cost(conn, epoch)
    # Each test has its own database, so epoch numbers repeat across tests and resumes: key by batch and segment.
    per_order = e.cost_per_confirmed_order_usd
    RUN["epochs"][f"{batch}:{SEGMENT}:{epoch}"] = {
        "batch": batch, "spend_usd": str(e.spend_usd), "confirmed": e.confirmed_orders,
        "per_order_usd": str(per_order) if per_order is not None else None}
    RUN["cases"].append({
        "case": case, "batch": batch, "segment": SEGMENT, "case_id": case_id, "epoch": epoch, "status": status,
        "confirmed": confirmed,
        "cost_usd": str(cost.cost_usd), "calls_sent": cost.calls_sent, "send": sent,
        "emission": {k: str(v) for k, v in row.items()} if row else None,
        "calls": [{k: (str(v) if isinstance(v, Decimal) else v) for k, v in c.items()} for c in calls]})
    save()


def save() -> None:
    per_model: dict = defaultdict(lambda: defaultdict(Decimal))
    for case in RUN["cases"]:
        for c in case["calls"]:
            if c["usage"] is None or c["billing_unknown"]:
                continue
            m = per_model[c["model"]]
            for k, v in call_metrics(c["usage"]).items():
                m[k] += Decimal(int(v))
            m["app_cost_usd"] += Decimal(c["cost_usd"])
            m["calls"] += 1
    RUN["per_model"] = {m: {k: str(v) for k, v in d.items()} for m, d in per_model.items()}
    RUN["intakes"] = len(RUN["cases"])
    RUN.setdefault("sent_at", datetime.now(UTC).isoformat(timespec="seconds"))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"p1-{LABEL}.json").write_text(json.dumps(RUN, indent=2, default=str) + "\n")


def test_p1_warm_batch(api, settings, sandbox, erp, model, writer):
    for case in todo(PDFS + EMAILS, "warm"):
        run_case(api, settings, erp, model, writer, case, "warm")


def test_p1_cold_batch(api, settings, sandbox, erp, model, writer):
    cases = todo(PDFS, "cold")
    if cases:
        time.sleep(COLD_GAP_S)   # past the warm batch's cache
    for n, case in enumerate(cases):
        if n:
            time.sleep(COLD_GAP_S)
        run_case(api, settings, erp, model, writer, case, "cold")
