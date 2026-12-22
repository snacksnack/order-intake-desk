"""Helpers for driving a deployed installation (RC1-873). Imports from tests/ stay in the runner: the runtime
images exclude tests/ (ADR 0008, scripts/check_image.py), so nothing here can leak into a Pod."""

import time
import uuid

import psycopg
from psycopg.rows import dict_row

from harbor import worker
from harbor.cost import load_budget
from harbor.storage import ObjectStore
from tests.browser.docs import extraction, make_pdf, po_number
from tests.integration.test_worker import stub
from tests.test_extraction import response

BUDGET = load_budget()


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


def stub_extract_all(settings, cases: dict[str, dict]) -> list[tuple[str, str]]:
    """Claim and process every queued extract job with the canned client, directly against the deployed
    database and object store. Only extract claims exist here (worker.claim claims nothing else); validation
    and submission stay with the real Pods. Returns [(case_id, outcome)]."""
    store = ObjectStore(settings)
    ran = []
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        while (claim := worker.claim(conn)) is not None:
            case = cases.get(claim.case_id)
            assert case is not None, f"an extract job exists for a case this test did not create: {claim.case_id}"
            client = stub(response(extraction(case["po"], quantity_2=case["quantity_2"])))
            ran.append((claim.case_id, worker.process(conn, store, client, BUDGET, claim)))
    return ran


def extract_jobs(dsn: str) -> list[dict]:
    with connect(dsn) as conn:
        return conn.execute("SELECT id, case_id, state, attempts, fencing_token, hold_reason FROM jobs "
                            "WHERE kind = 'extract' ORDER BY id").fetchall()


def held_cases(dsn: str) -> list[dict]:
    with connect(dsn) as conn:
        return conn.execute("SELECT id, status FROM cases WHERE status = 'technical_hold'").fetchall()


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


# --- destination evidence (the sandbox database is the ground truth) ----------------------------------------
def destination(sandbox_dsn: str, external_ref: str) -> dict:
    with connect(sandbox_dsn) as conn:
        orders = conn.execute("SELECT id, payload_sha256 FROM orders WHERE external_ref = %s",
                              (external_ref,)).fetchall()
        received = conn.execute("SELECT idempotency_key, body_sha256 FROM received_requests "
                                "WHERE external_ref = %s ORDER BY id", (external_ref,)).fetchall()
    return {"orders": orders, "received": received}


def wait_order(sandbox_dsn: str, external_ref: str, timeout: int = 180) -> dict:
    """Submission runs in a real Pod with a real 120s lease; the bound accommodates one claim cycle."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        truth = destination(sandbox_dsn, external_ref)
        if truth["orders"]:
            return truth
        time.sleep(2)
    raise AssertionError(f"no destination order for {external_ref} after {timeout}s")
