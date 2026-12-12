"""Held-out run (RC1-751, ADR 0034 section 4). BILLED: only under an approved cap, once per frozen config.

    HARBOR_PAID_RUN=1 HARBOR_HELDOUT_CONFIG=eval/heldout/config-<run>.json \
        uv run pytest tests/integration/paid/test_heldout_run.py -q -s

The runner never sees expected answers. It reads the manifest for case IDs, formats and artifact paths only, and
sends the customer-facing documents through the real application path:
- upload (PDF) or paste (email, the only email path before RC1-755); any other format is offered to intake as is and
  its refusal recorded;
- the worker with the real model client, every send authorized by the run's spend ledger first;
- validation of revision 1 against the sandbox ERP's live prices and stock, read through the adapter.

It stops at review readiness: no approval, no submission (the fault suite judges submission on destination truth).
For each case it copies the app's own record to eval/results/heldout/run-<run>.json, which scripts/heldout_score.py
scores. The config, frozen and committed before the first call, must match the code exactly, or nothing is sent.

One scored run: an existing results file is never overwritten. HARBOR_HELDOUT_RESUME=1 continues the same run after a
harness crash: a case that never reached the model runs; a case whose call was sent but not recorded is reported as a
harness failure with its spend, never rerun.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic
import pytest
from fastapi.testclient import TestClient

from harbor.cost import load_budget
from harbor.db import connect
from harbor.erp import ErpAdapter
from harbor.erp_facts import ErpFacts
from harbor.extraction.extract import _usage
from harbor.extraction.prompt import PROMPT_VERSION
from harbor.extraction.schema import SCHEMA_VERSION
from harbor.hashing import sha256_file
from harbor.parsing.document import PARSER_VERSION
from harbor.resolution import RESOLVER_VERSION
from harbor.spend import SpendLedger
from harbor.storage import ObjectStore
from harbor.validation import RULESET_VERSION
from harbor.worker import CLIENT_TIMEOUT_S, work_one
from sandbox_erp.app import create_app as create_sandbox
from tests.integration.paid.test_p1_cost_pipeline import email_text
from tests.integration.test_corrections import validate_next
from tests.integration.test_sandbox_erp import API, http, sandbox  # noqa: F401
from tests.integration.test_submit_worker import fresh_dataset  # noqa: F401  (autouse: a fresh ERP dataset)
from tests.integration.test_worker import SNAPSHOT

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "eval" / "results" / "heldout"
CONFIG_PATH = os.environ.get("HARBOR_HELDOUT_CONFIG")
RESUME = os.environ.get("HARBOR_HELDOUT_RESUME") == "1"
MEDIA = {".pdf": "application/pdf", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}

pytestmark = pytest.mark.skipif(
    os.environ.get("HARBOR_PAID_RUN") != "1" or not CONFIG_PATH or not os.environ.get("ANTHROPIC_API_KEY"),
    reason="billed: runs only with HARBOR_PAID_RUN=1, HARBOR_HELDOUT_CONFIG and ANTHROPIC_API_KEY")


def live_versions() -> dict:
    """What this checkout would send and how it would judge it. The frozen config must equal this."""
    budget = load_budget()
    extraction = budget.doc["calls"]["extraction"]
    return {
        "model": extraction["model"], "effort": extraction["effort"], "prompt_version": PROMPT_VERSION,
        "schema_version": SCHEMA_VERSION, "parser_version": PARSER_VERSION, "resolver_version": RESOLVER_VERSION,
        "ruleset_version": RULESET_VERSION, "budget_version": budget.doc["budget_version"],
        "price_table_version": budget.prices.version,
        "reference_manifest_sha256": sha256_file(ROOT / "reference" / "v1" / "MANIFEST.json"),
    }


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def frozen_config(path: Path) -> dict:
    """Refuse to start unless the committed config matches this checkout and nothing has changed since it froze."""
    cfg = json.loads(path.read_text())
    problems = []
    if git("status", "--porcelain", "--untracked-files=no"):
        problems.append("the working tree has uncommitted changes")
    if not path.is_relative_to(ROOT) or git("log", "-1", "--format=%H", "--", str(path.relative_to(ROOT))) == "":
        problems.append("the config is not committed")
    changed = git("diff", "--name-only", cfg["code_commit"], "HEAD", "--", ".", ":!eval/heldout", ":!eval/results")
    if changed:
        problems.append(f"code changed since {cfg['code_commit'][:8]}: {changed.splitlines()}")
    live = live_versions()
    problems += [f"{k}: frozen {cfg['versions'].get(k)!r}, live {v!r}" for k, v in live.items()
                 if cfg["versions"].get(k) != v]
    manifest = ROOT / cfg["manifest"]["path"]
    if sha256_file(manifest) != cfg["manifest"]["sha256"]:
        problems.append("the manifest does not match its frozen hash")
    assert not problems, "frozen config refused: " + "; ".join(problems)
    return cfg


class SpendCapReached(Exception):
    """Raised before sending: the run stops rather than cross its approved cap."""


class Guarded:
    """The real client; each send is authorized by the run's ledger first and recorded against its case after."""

    def __init__(self, ledger: SpendLedger, budget, case: str):
        self.ledger, self.budget, self.case = ledger, budget, case
        self.client = anthropic.Anthropic(max_retries=0, timeout=CLIENT_TIMEOUT_S)
        self.messages, self.counted = self, 0

    def count_tokens(self, **kwargs):
        answer = self.client.messages.count_tokens(**kwargs)
        self.counted = answer.input_tokens
        return answer

    def create(self, **kwargs):
        worst = self.budget.prices.request_worst_case(kwargs["model"], self.counted, kwargs["max_tokens"])
        if not self.ledger.authorize(worst):
            raise SpendCapReached(f"worst case ${worst} would cross the run's cap")
        self.ledger.record(Decimal(0), phase="sending", case=self.case, worst_case_usd=str(worst))   # marks it sent
        resp = self.client.messages.create(**kwargs)
        self.ledger.record(self.budget.prices.call_cost(kwargs["model"], _usage(resp.usage)), case=self.case,
                           model=kwargs["model"])
        return resp


def sent_for(ledger_path: Path, case: str) -> Decimal | None:
    """Spend the ledger holds for a case, or None if no call for it was ever sent."""
    if not ledger_path.exists():
        return None
    calls = [json.loads(x) for x in ledger_path.read_text().splitlines() if x.strip()]
    mine = [c for c in calls if c.get("kind") == "call" and c.get("case") == case]
    return sum((Decimal(c["cost_usd"]) for c in mine), Decimal(0)) if mine else None


def intake(client, case: dict) -> tuple[int, dict]:
    """Offer the case's customer-facing document to intake the way a user could today."""
    path = ROOT / case["artifacts"][0]["path"]
    key = {"Idempotency-Key": f"heldout-{uuid.uuid4()}"}
    if path.suffix == ".eml":
        r = client.post("/api/intakes/paste", json={"text": email_text(case["case_id"])}, headers=key)
    else:
        media = MEDIA.get(path.suffix, "application/octet-stream")
        r = client.post("/api/intakes", files={"file": (path.name, path.read_bytes(), media)}, headers=key)
    return r.status_code, r.json()


def app_record(settings, case_id: str) -> dict:
    """The application's own record of the case: the source of truth the scorer reads."""
    with connect(settings.database_url) as conn:
        case = conn.execute("SELECT id, status, received_at FROM cases WHERE id = %s", (case_id,)).fetchone()
        extraction = conn.execute("SELECT * FROM extraction_results WHERE case_id = %s ORDER BY id DESC LIMIT 1",
                                  (case_id,)).fetchone()
        revision = conn.execute("SELECT * FROM revisions WHERE case_id = %s ORDER BY id LIMIT 1",
                                (case_id,)).fetchone()
        report = conn.execute("SELECT * FROM validation_reports WHERE case_id = %s ORDER BY id LIMIT 1",
                              (case_id,)).fetchone()
        calls = conn.execute("SELECT model, effort, attempt, result, state, usage, cost_usd, worst_case_usd, "
                             "latency_s, stop_reason, prompt_version, schema_version, parser_version, "
                             "budget_version, price_table_version, input_hash, created_at FROM model_calls "
                             "WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()
    return {"case": case, "extraction": extraction, "revision_1": revision, "report_1": report, "model_calls": calls}


def save(path: Path, run: dict) -> None:
    path.write_text(json.dumps(run, indent=2, default=str, sort_keys=True) + "\n")


def test_heldout_run(client, settings, sandbox):
    cfg = frozen_config(ROOT / CONFIG_PATH)
    budget = load_budget()
    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / f"run-{cfg['run']}.json"
    ledger_path = OUT / f"ledger-{cfg['run']}.jsonl"
    if out.exists() and not RESUME:
        pytest.fail(f"{out.name} exists: one scored run per config; a finding is a ticket, not a rerun")
    run = json.loads(out.read_text()) if out.exists() else {
        "run": cfg["run"], "config": CONFIG_PATH, "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_head": git("rev-parse", "HEAD"), "cases": {}}
    ledger = SpendLedger(ledger_path, Decimal(cfg["spend_cap_usd"]), Decimal(cfg["spend_cap_usd"]), label=cfg["run"])
    facts = ErpFacts(ErpAdapter("http://sandbox", API, client=TestClient(create_sandbox(sandbox))))
    manifest = json.loads((ROOT / cfg["manifest"]["path"]).read_text())

    for case in manifest["cases"]:
        name = case["case_id"]
        done = run["cases"].get(name)
        if done and done["state"] != "in_progress":
            continue
        if done:   # a resume after a crash in this case
            spent = sent_for(ledger_path, name)
            if spent is not None:
                run["cases"][name] = {**done, "state": "harness_failure", "spent_usd": str(spent),
                                      "note": "call sent, outcome not recorded; not rerun (ADR 0034 section 4)"}
                save(out, run)
                continue
        run["cases"][name] = {"state": "in_progress", "delivered_as": None}
        save(out, run)
        t0 = time.time()
        status, body = intake(client, case)
        delivered = "pasted text" if case["artifacts"][0]["path"].endswith(".eml") else "upload"
        entry = {"delivered_as": delivered, "intake_http": status, "intake_seconds": round(time.time() - t0, 3)}
        if status not in (200, 201):
            run["cases"][name] = {**entry, "state": "refused_at_intake", "error": body.get("error") or body}
            save(out, run)
            continue
        case_id = body["case"]["case_id"]
        try:
            work_one(settings, ObjectStore(settings), Guarded(ledger, budget, name), budget, SNAPSHOT)
        except SpendCapReached as e:
            run["cases"][name] = {**entry, "state": "spend_cap_reached", "case_id": case_id, "error": str(e)}
            save(out, run)
            break
        with connect(settings.database_url) as conn:
            st = conn.execute("SELECT status FROM cases WHERE id = %s", (case_id,)).fetchone()["status"]
        if st == "draft_ready":
            validate_next(settings, facts)
        run["cases"][name] = {**entry, "state": "recorded", "case_id": case_id, "record": app_record(settings, case_id)}
        save(out, run)

    run["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    run["spent_usd"] = str(sum((Decimal(json.loads(x)["cost_usd"]) for x in ledger_path.read_text().splitlines()
                                if x.strip() and json.loads(x).get("kind") == "call"), Decimal(0))
                       if ledger_path.exists() else "0")
    save(out, run)

