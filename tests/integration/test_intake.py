import io
import json
import signal
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen.canvas import Canvas

from harbor.api.app import create_app
from harbor.hashing import sha256_bytes
from harbor.intake.service import Limits
from harbor.settings import Settings
from harbor.storage import object_key
from tests.integration.conftest import SAME_ORIGIN, count

FIX = Path(__file__).resolve().parent.parent.parent / "fixtures"
PDF = (FIX / "LF-01" / "WM-PO-24-0187.pdf").read_bytes()
PASTE = "PO BHD-PO-1192 for Harbor Street:\n2 cases of disinfecting wipes\n1 pack yellow sticky notes 3x3\n"


def pdf() -> bytes:
    """The LF-01 PDF with a comment after %%EOF that makes its bytes new. Tests share one database, and bytes it has
    already accepted are a repeat delivery (RC1-745), so a test that needs a new case uploads its own."""
    return PDF + f"\n% test {uuid.uuid4()}\n".encode()


def paste_text() -> str:
    return f"{PASTE}Ref {uuid.uuid4()}\n"


def key() -> str:
    return f"test-{uuid.uuid4()}"


def upload(client, data=None, name="po.pdf", k=None, ctype="application/pdf"):
    data = pdf() if data is None else data
    return client.post("/api/intakes", files={"file": (name, data, ctype)}, headers={"Idempotency-Key": k or key()})


def test_pdf_upload_is_durable_before_success(client, settings, store):
    doc = pdf()
    r = upload(client, doc, "WM-PO-24-0187.pdf")
    assert r.status_code == 201, r.text
    case = r.json()["case"]
    art = case["artifacts"][0]
    assert art["sha256"] == sha256_bytes(doc) and art["pages"] == 1 and art["filename"] == "WM-PO-24-0187.pdf"
    assert "object_key" not in art   # keys are internal (RC1-762): clients name the SHA-256 and get a link
    assert store.get(object_key(art["sha256"])) == doc  # the original, byte for byte
    assert art["delivery"]["channel"] == "upload" and art["delivery"]["declared_media_type"] == "application/pdf"
    assert case["jobs"] == [{"kind": "extract", "state": "queued", "attempts": 0, "hold_reason": None, "resumes": 0}]
    assert case["submitted_by"] == "dev:local" and r.headers["X-Request-Id"] == art["delivery"]["request_id"]


def test_pasted_text_is_stored_as_received(client, store):
    text = paste_text()
    r = client.post("/api/intakes/paste", json={"text": text}, headers={"Idempotency-Key": key()})
    assert r.status_code == 201, r.text
    art = r.json()["case"]["artifacts"][0]
    assert r.json()["case"]["channel"] == "paste" and store.get(object_key(art["sha256"])) == text.encode()


def test_retrying_the_same_intent_returns_the_same_case(client, settings):
    k, doc = key(), pdf()
    first = upload(client, doc, k=k)
    before = {t: count(settings, t) for t in ("cases", "jobs", "case_artifacts")}
    again = upload(client, doc, k=k)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["replayed"] and again.json()["case"]["case_id"] == first.json()["case"]["case_id"]
    assert {t: count(settings, t) for t in before} == before


def test_reusing_a_key_for_different_content_is_refused(client):
    k = key()
    assert upload(client, k=k).status_code == 201
    r = client.post("/api/intakes/paste", json={"text": PASTE}, headers={"Idempotency-Key": k})
    assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_concurrent_retries_create_one_case(client, settings):
    k, doc = key(), pdf()
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: upload(client, doc, k=k), range(8)))
    ids = {r.json()["case"]["case_id"] for r in results}
    assert len(ids) == 1 and sorted(r.status_code for r in results).count(201) == 1


def test_same_document_in_two_intakes_is_one_case_with_two_deliveries(client, settings):
    """AT-14 (RC1-745): identical bytes under a new key reuse the case: a second delivery, no second case or job."""
    doc = pdf()
    a, b = upload(client, doc), upload(client, doc)
    case_a = a.json()["case"]["case_id"]
    assert a.status_code == 201 and b.status_code == 200
    assert b.json()["case"]["case_id"] == case_a and b.json()["repeat_of"] == case_a
    assert [d["kind"] for d in b.json()["case"]["deliveries"]] == ["first", "repeat_artifact"]
    with psycopg.connect(settings.database_url) as conn:
        n = conn.execute("SELECT count(*) FROM artifacts WHERE sha256 = %s", (sha256_bytes(doc),)).fetchone()[0]
        cases = conn.execute("SELECT count(DISTINCT case_id) FROM case_artifacts WHERE artifact_sha256 = %s",
                             (sha256_bytes(doc),)).fetchone()[0]
        jobs = conn.execute("SELECT count(*) FROM jobs WHERE case_id = %s", (case_a,)).fetchone()[0]
    assert (n, cases, jobs) == (1, 1, 1)


@pytest.mark.parametrize("point", ["after_object_put", "before_commit"])
def test_exception_before_commit_rolls_back_and_the_retry_completes(settings, store, point):
    """An error inside the request rolls the transaction back; the next request with the same key completes."""
    def crash(at):
        if at == point:
            raise RuntimeError(f"injected crash at {at}")

    # A document no other test uploads: bytes already accepted would be a repeat delivery and never reach the hook.
    doc = (FIX / {"after_object_put": "LF-02/WM-PO-24-0193.pdf", "before_commit": "LF-03/WM-PO-24-0196.pdf"}[point]
           ).read_bytes()
    before = {t: count(settings, t) for t in ("cases", "jobs", "case_artifacts", "intake_requests")}
    k = key()
    crashing = TestClient(create_app(settings, store, hook=crash), raise_server_exceptions=False, headers=SAME_ORIGIN)
    assert upload(crashing, doc, k=k).status_code == 500
    assert {t: count(settings, t) for t in before} == before  # nothing committed
    assert store.get(object_key(sha256_bytes(doc))) == doc   # the object may exist, unreferenced

    restarted = TestClient(create_app(settings, store), headers=SAME_ORIGIN)     # a new process, same key
    r = upload(restarted, doc, k=k)
    assert r.status_code == 201 and r.json()["case"]["jobs"][0]["state"] == "queued"


REPO = Path(__file__).resolve().parent.parent.parent


def run_child(settings, k: str, path: Path, kill_at: str | None = None) -> subprocess.CompletedProcess:
    cfg = {"settings": settings.__dict__, "key": k, "path": str(path), "kill_at": kill_at}
    return subprocess.run([sys.executable, "-m", "tests.integration.crash_child", json.dumps(cfg)], cwd=REPO,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("point", ["after_object_put", "before_commit"])
def test_process_killed_mid_intake_recovers_from_a_separate_process(settings, store, point):
    """SIGKILL at each injection point: no cleanup runs. Nothing is committed, and a new process completes it."""
    path = FIX / {"after_object_put": "LF-04/WM-PO-24-0198.pdf", "before_commit": "LF-05/WM-PO-24-0201.pdf"}[point]
    doc = path.read_bytes()
    k = key()
    before = {t: count(settings, t) for t in ("cases", "jobs", "case_artifacts", "intake_requests")}

    killed = run_child(settings, k, path, kill_at=point)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert {t: count(settings, t) for t in before} == before  # the open transaction died with the process
    assert store.get(object_key(sha256_bytes(doc))) == doc    # the object was written first

    retry = run_child(settings, k, path)                       # a separate process, same intent
    assert retry.returncode == 0, retry.stderr
    created = json.loads(retry.stdout)
    assert created["status"] == 201
    again = json.loads(run_child(settings, k, path).stdout)
    assert again == {"status": 200, "case_id": created["case_id"]}
    with psycopg.connect(settings.database_url) as conn:
        rows = conn.execute("SELECT j.state FROM intake_requests r JOIN jobs j ON j.case_id = r.case_id "
                            "WHERE r.idempotency_key = %s", (k,)).fetchall()
    assert rows == [("queued",)]


def test_a_committed_case_survives_a_restart(settings, store):
    k, doc = key(), pdf()
    first = upload(TestClient(create_app(settings, store), headers=SAME_ORIGIN), doc, k=k)
    case_id = first.json()["case"]["case_id"]
    # The response was lost; the client retries against a new process.
    fresh = TestClient(create_app(settings, store), headers=SAME_ORIGIN)
    assert upload(fresh, doc, k=k).json()["case"]["case_id"] == case_id
    assert fresh.get(f"/api/cases/{case_id}").json()["case"]["artifacts"][0]["sha256"] == sha256_bytes(doc)


def _scanned_pdf() -> bytes:
    buf = io.BytesIO()
    c = Canvas(buf)
    c.rect(72, 72, 300, 400, fill=1)  # an image-like page with no text layer
    c.save()
    return buf.getvalue()


@pytest.mark.parametrize("data, name, status, code", [
    ((FIX / "SD-01" / "CVUSD-PO-000451.xlsx").read_bytes(), "order.xlsx", 415, "UNSUPPORTED_FORMAT"),
    ((FIX / "DG-01" / "message-1.eml").read_bytes(), "order.eml", 415, "UNSUPPORTED_FORMAT"),
    (b"\x89PNG\r\n\x1a\n" + b"0" * 64, "scan.png", 415, "UNSUPPORTED_FORMAT"),
    (b"%PDF-1.4 broken", "bad.pdf", 422, "UNREADABLE_FILE"),
    (b"", "empty.pdf", 422, "EMPTY_INPUT"),
])
def test_other_inputs_are_refused_with_an_actionable_error(client, settings, data, name, status, code):
    before = count(settings, "cases")
    r = upload(client, data, name)
    assert r.status_code == status and r.json()["error"]["code"] == code
    assert len(r.json()["error"]["message"]) > 20 and count(settings, "cases") == before


def test_scanned_pdf_is_refused_before_storage(client):
    r = upload(client, _scanned_pdf(), "scan.pdf")
    assert r.status_code == 422 and r.json()["error"]["code"] == "NO_TEXT_LAYER"
    assert "paste the order text" in r.json()["error"]["message"]


def test_size_limit_and_missing_key(settings, store):
    app = create_app(settings, store)
    app.state.limits = Limits(max_file_bytes=1000, max_pdf_pages=25)
    c = TestClient(app, headers=SAME_ORIGIN)
    assert upload(c).json()["error"]["code"] == "FILE_TOO_LARGE"
    r = c.post("/api/intakes", files={"file": ("po.pdf", PDF, "application/pdf")})
    assert r.status_code == 400 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    blank = c.post("/api/intakes/paste", json={"text": "  \n "}, headers={"Idempotency-Key": key()})
    assert blank.json()["error"]["code"] == "EMPTY_INPUT"


def test_auth_fails_closed_when_not_configured(settings, store):
    closed = Settings(**{**settings.__dict__, "auth_mode": ""})
    c = TestClient(create_app(closed, store), headers=SAME_ORIGIN)
    assert upload(c).status_code == 401
    assert c.get("/healthz").status_code == 200


def test_originals_are_append_only_in_the_database(client, settings):
    upload(client)
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE artifacts SET media_type = 'x'")


def test_readiness_checks_both_stores(client):
    assert client.get("/readyz").json() == {"database": True, "object_store": True, "schema": True}
