"""Helpers for driving a deployed installation (RC1-873). Imports from tests/ stay in the runner: the runtime
images exclude tests/ (ADR 0008, scripts/check_image.py), so nothing here can leak into a Pod."""

import os
import subprocess
import time
import uuid
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from harbor import worker
from harbor.cost import load_budget
from harbor.storage import ObjectStore
from tests.browser.docs import extraction, make_pdf, po_number
from tests.integration.test_worker import stub
from tests.test_extraction import response

BUDGET = load_budget()
REPO = Path(__file__).resolve().parent.parent.parent


def run_deploy(cluster, command: str, *args: str, needs_api_port: bool = False) -> subprocess.CompletedProcess:
    """Run a scripts/k8s/deploy.sh command against the test target (the operator's own release procedure,
    RC1-870/871). Commands that verify through the API take their own forward on the publicOrigin port, so the
    suite's forward is released first and the caller re-ensures it after.

    K8S_EXTRA_APP_VALUES (RC1-881): the target environment's own app overlay file(s), space-separated,
    appended after the caller's --app-values whenever the call deploys the SUITE'S PRIMARY installation.
    Without it, a test's upgrade would strip an environment's overlay (its publicOrigin, its endpoints) and
    every later request would fail the app's Origin check. Secondary installations a test provisions for
    itself (RC1-876's environment B) carry their own values and are left alone."""
    if needs_api_port:
        cluster.release_api_forward()
    deploy_args = list(args)
    primary = (cluster.context == os.environ.get("K8S_CONTEXT")
               and cluster.namespace == os.environ.get("K8S_NAMESPACE"))
    if "--app-values" in deploy_args and primary:
        for path in os.environ.get("K8S_EXTRA_APP_VALUES", "").split():
            deploy_args += ["--app-values", path]
    return subprocess.run([str(REPO / "scripts" / "k8s" / "deploy.sh"), command,
                           "--context", cluster.context, "--namespace", cluster.namespace, *deploy_args],
                          capture_output=True, text=True, cwd=REPO)


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, row_factory=dict_row)


# --- intake and stub extraction (the runner's half of the pipeline) -----------------------------------------
def intake_pdf(api, *, quantity_2: bool = True) -> dict:
    """Upload one synthetic purchase order through the deployed API. Unique bytes and PO per call: identical
    bytes are a repeat delivery and one PO allows one open intent."""
    po = po_number()
    pdf = make_pdf(po)
    r = api.post("/api/intakes", files={"file": ("po.pdf", pdf, "application/pdf")},
                 headers={"Idempotency-Key": f"k8s-{uuid.uuid4()}"})
    assert r.status_code == 201, r.text
    return {"case_id": r.json()["case"]["case_id"], "po": po, "pdf": pdf, "quantity_2": quantity_2}


def stub_extract_all(settings, cases: dict[str, dict], store=None) -> list[tuple[str, str]]:
    """Claim and process every queued extract job with the canned client, directly against the deployed
    database and object store. Only extract claims exist here (worker.claim claims nothing else); validation
    and submission stay with the real Pods. Returns [(case_id, outcome)].

    A claim for a case not in `cases` fails the test AFTER the loop finishes: aborting mid-loop would leave
    this test's own jobs queued for a Pod's dummy model key, cascading one failure into the whole session."""
    store = store or ObjectStore(settings)
    ran, foreign = [], []
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        while (claim := worker.claim(conn)) is not None:
            case = cases.get(claim.case_id)
            if case is None:
                # Not ours: extract it with a plainly-wrong draft so nothing stays claimable, then report it.
                foreign.append(claim.case_id)
                client = stub(response(extraction(po_number())))
                worker.process(conn, store, client, BUDGET, claim)
                continue
            client = stub(response(extraction(case["po"], quantity_2=case["quantity_2"])))
            ran.append((claim.case_id, worker.process(conn, store, client, BUDGET, claim)))
    assert not foreign, f"extract jobs existed for cases this test did not create: {foreign}"
    return ran


def extract_jobs(dsn: str) -> list[dict]:
    with connect(dsn) as conn:
        return conn.execute("SELECT id, case_id, state, attempts, fencing_token, hold_reason FROM jobs "
                            "WHERE kind = 'extract' ORDER BY id").fetchall()


def held_cases(dsn: str, since=None) -> list[dict]:
    """Cases in technical_hold, optionally only those that moved since a DB timestamp (db_now at test start):
    a reused namespace may carry residue from an earlier failed session, which is not this run's evidence."""
    with connect(dsn) as conn:
        if since is None:
            return conn.execute("SELECT id, status FROM cases WHERE status = 'technical_hold'").fetchall()
        return conn.execute("SELECT id, status FROM cases WHERE status = 'technical_hold' "
                            "AND received_at >= %s", (since,)).fetchall()


def db_now(dsn: str):
    with connect(dsn) as conn:
        return conn.execute("SELECT now() AS t").fetchone()["t"]


# --- the deployed Pods' half --------------------------------------------------------------------------------
def wait_case(api, case_id: str, statuses: set[str], timeout: int = 120) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        case = api.get(f"/api/cases/{case_id}").json()["case"]
        last = case["status"]
        if last in statuses:
            return case
        time.sleep(2)
    raise AssertionError(f"case {case_id} is '{last}', not in {statuses}, after {timeout}s")


def wait_approvable(api, case_id: str, timeout: int = 120) -> dict:
    """Poll the approval preview until the deployed workers' validation makes it approvable."""
    deadline = time.monotonic() + timeout
    preview = None
    while time.monotonic() < deadline:
        preview = api.get(f"/api/cases/{case_id}/approval").json()
        if (preview.get("report") or {}).get("approvable") and not preview.get("unbuildable"):
            return preview
        time.sleep(2)
    raise AssertionError(f"case {case_id} never became approvable in {timeout}s: "
                         f"report={preview.get('report')} unbuildable={preview.get('unbuildable')}")


def approve(api, case_id: str, preview: dict) -> dict:
    r = api.post(f"/api/cases/{case_id}/approve",
                 json={"revision": preview["revision"]["number"], "report_id": preview["report"]["id"],
                       "payload_sha256": preview["payload_sha256"],
                       "client_request_id": f"k8s-approve-{case_id}"})
    assert r.status_code == 201, r.text
    return r.json()


# --- recovery scenarios (RC1-874) ----------------------------------------------------------------------------
def prepare_cases(cluster, api, settings, harbor_dsn, n: int, store=None) -> list[dict]:
    """Intake and stub-extract n cases with the workers down, leaving nothing extractable for a Pod."""
    cluster.scale_workers(0)
    cases = [intake_pdf(api) for _ in range(n)]
    ran = dict(stub_extract_all(settings, {c["case_id"]: c for c in cases}, store=store))
    assert all(ran.get(c["case_id"]) == "draft" for c in cases), ran
    claimable = [j for j in extract_jobs(harbor_dsn) if j["state"] in ("queued", "running")]
    assert not claimable, f"extract jobs left claimable for a Pod: {claimable}"
    return cases


def make_approvable(api, case: dict) -> dict:
    """Wait for the deployed workers' validation, read the preview into the case, return it."""
    preview = wait_approvable(api, case["case_id"])
    case["preview"] = preview
    case["external_ref"] = preview["payload"]["external_ref"]
    return case


def arm_fault(erp_admin, kind: str, external_ref: str, params: dict, times: int = 1) -> int:
    r = erp_admin.post("/admin/faults", json={"kind": kind, "external_ref": external_ref,
                                              "params": params, "times": times})
    assert r.status_code == 200, r.text
    return r.json()["fault_id"]


def wait_fault_event(erp_admin, external_ref: str, timeout: int = 30) -> dict:
    """The destination's own ground truth for the armed fault: the order WAS committed (RC1-874)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = erp_admin.get("/admin/fault-events").json()["events"]
        hit = [e for e in events if e["external_ref"] == external_ref and e["ground_truth"].get("order_created")]
        if hit:
            return hit[0]
        time.sleep(0.3)
    raise AssertionError(f"no order_created fault event for {external_ref} within {timeout}s")


def submission_evidence(harbor_dsn: str, case_id: str) -> dict:
    """Harbor's own record for the case's intent: attempts and lookups in order, each with its outcome (or
    None). A lost attempt keeps no outcome; a later claimant confirms by lookup (submission_lookups), and the
    intent then names its confirming evidence (confirmed_attempt_id or confirmed_lookup_id)."""
    with connect(harbor_dsn) as conn:
        intent = conn.execute("SELECT id, status, external_ref, idempotency_key, confirmed_attempt_id, "
                              "confirmed_lookup_id FROM submission_intents WHERE case_id = %s",
                              (case_id,)).fetchone()
        if intent is None:
            return {"intent": None, "attempts": [], "lookups": []}
        attempts = conn.execute(
            "SELECT a.attempt_no, a.fencing_token, a.idempotency_key, a.started_at, "
            "o.classification, o.verified, o.replayed FROM submission_attempts a "
            "LEFT JOIN submission_attempt_outcomes o ON o.attempt_id = a.id "
            "WHERE a.intent_id = %s ORDER BY a.attempt_no", (intent["id"],)).fetchall()
        lookups = conn.execute(
            "SELECT l.id, l.fencing_token, o.classification, o.verified, o.order_id FROM submission_lookups l "
            "LEFT JOIN submission_lookup_outcomes o ON o.lookup_id = l.id "
            "WHERE l.intent_id = %s ORDER BY l.id", (intent["id"],)).fetchall()
    return {"intent": intent, "attempts": attempts, "lookups": lookups}


def wait_attempt(harbor_dsn: str, case_id: str, attempt_no: int, timeout: int = 60) -> dict:
    """Wait until attempt attempt_no exists (committed before any bytes are sent, so it is visible mid-flight)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ev = submission_evidence(harbor_dsn, case_id)
        if len(ev["attempts"]) >= attempt_no:
            return ev
        time.sleep(0.3)
    raise AssertionError(f"case {case_id} never reached submission attempt {attempt_no} in {timeout}s")


def submit_job(harbor_dsn: str, case_id: str) -> dict | None:
    with connect(harbor_dsn) as conn:
        return conn.execute("SELECT id, state, attempts, fencing_token FROM jobs "
                            "WHERE kind = 'submit' AND case_id = %s", (case_id,)).fetchone()


# --- destination evidence (the sandbox database is the ground truth) ----------------------------------------
def destination(sandbox_dsn: str, external_ref: str) -> dict:
    with connect(sandbox_dsn) as conn:
        orders = conn.execute("SELECT id, payload_sha256 FROM orders WHERE external_ref = %s",
                              (external_ref,)).fetchall()
        received = conn.execute("SELECT idempotency_key, body_sha256 FROM received_requests "
                                "WHERE external_ref = %s ORDER BY id", (external_ref,)).fetchall()
        reserved = conn.execute("SELECT coalesce(sum(r.base_quantity), 0) AS n FROM reservations r "
                                "JOIN orders o ON o.id = r.order_id WHERE o.external_ref = %s",
                                (external_ref,)).fetchone()["n"]
    return {"orders": orders, "received": received, "reserved": reserved}


def wait_order(sandbox_dsn: str, external_ref: str, timeout: int = 180) -> dict:
    """Submission runs in a real Pod with a real 120s lease; the bound accommodates one claim cycle."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        truth = destination(sandbox_dsn, external_ref)
        if truth["orders"]:
            return truth
        time.sleep(2)
    raise AssertionError(f"no destination order for {external_ref} after {timeout}s")
