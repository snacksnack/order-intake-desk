# ruff: noqa: F811  (pytest fixtures imported from other modules are parameters here by design)
"""Browser tests of the review screen (RC1-760, ADR 0026): the production build, served by the API on a fixed local
origin, against real Postgres and S3 (compose.yaml), in headless Chromium. No model call: extraction is stubbed, and
validation runs only when a test pumps it, with ERP-shaped facts from a test double.

Collected only with HARBOR_BROWSER=1 (tests/conftest.py). With it set, the session fails if no test ran or any was
skipped, so the CI job cannot pass by collecting nothing.
"""

import dataclasses
import os
import threading
import time
import uuid
from pathlib import Path

import boto3
import httpx
import psycopg
import pytest
import uvicorn
from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from psycopg.types.json import Jsonb

from harbor.api.app import create_app
from harbor.db import connect
from harbor.settings import DEFAULT_WEB_DIR
from harbor.storage import ObjectStore
from harbor.validation_jobs import claim, process
from harbor.worker import work_one
from tests.browser.docs import extraction, make_pdf, po_number
from tests.integration.conftest import S3_ENDPOINT, settings  # noqa: F401  (session fixture: fresh database)
from tests.integration.test_approval import ErpLive
from tests.integration.test_worker import BUDGET, stub
from tests.test_extraction import response

PORT, VIEWER_PORT = 58760, 58761
ORIGIN, VIEWER_ORIGIN = f"http://127.0.0.1:{PORT}", f"http://127.0.0.1:{VIEWER_PORT}"
BOTH = ("reviewer", "approver")


def pytest_sessionfinish(session, exitstatus):
    if os.environ.get("HARBOR_BROWSER") != "1":
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    stats = reporter.stats if reporter else {}
    if not stats.get("passed") or stats.get("skipped"):
        session.exitstatus = 1
        if reporter:
            reporter.write_line("browser tests: none passed or some were skipped; the browser job requires them all")


def web_dist() -> Path:
    root = Path(os.environ.get("HARBOR_WEB_DIR") or DEFAULT_WEB_DIR)
    if not (root / "index.html").is_file():
        pytest.fail(f"no built review screen at {root} (cd web && npm ci && npm run build)")
    return root


@pytest.fixture(scope="session")
def bucket(settings):  # noqa: F811
    """The app's originals bucket for this session, with the repository's CORS rule for both test origins."""
    s3 = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1")
    name = f"harbor-web-{uuid.uuid4().hex[:8]}"
    s3.create_bucket(Bucket=name)
    s3.put_bucket_cors(Bucket=name, CORSConfiguration={"CORSRules": [{
        "AllowedOrigins": [ORIGIN, VIEWER_ORIGIN], "AllowedMethods": ["GET"], "AllowedHeaders": ["Range"],
        "ExposeHeaders": ["Accept-Ranges", "Content-Disposition", "Content-Length", "Content-Range", "Content-Type"],
        "MaxAgeSeconds": 600}]})
    return name


def _serve(app, port: int):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError(f"server on {port} did not start")
        time.sleep(0.05)
    return server, thread


@pytest.fixture(scope="session")
def app_settings(settings, bucket):  # noqa: F811
    return dataclasses.replace(settings, s3_bucket=bucket, auth_mode="dev-local", dev_roles=BOTH,
                               public_origin=ORIGIN, web_dir=str(web_dist()))


@pytest.fixture(scope="session")
def server(app_settings):
    """The reviewer+approver screen (one demo identity may hold both, PRD section 4), and a viewer-only one."""
    main = _serve(create_app(app_settings, ObjectStore(app_settings)), PORT)
    viewer_settings = dataclasses.replace(app_settings, dev_roles=("viewer",), public_origin=VIEWER_ORIGIN)
    viewer = _serve(create_app(viewer_settings, ObjectStore(viewer_settings)), VIEWER_PORT)
    yield
    for srv, thread in (main, viewer):
        srv.should_exit = True
        thread.join(timeout=10)


@pytest.fixture(autouse=True)
def quiet_queue(app_settings):
    """Nothing claimable but what this test creates."""
    with psycopg.connect(app_settings.database_url) as conn:
        conn.execute("UPDATE jobs SET state = 'done' WHERE state IN ('queued', 'running', 'retry_scheduled')")


@pytest.fixture
def api(server):
    with httpx.Client(base_url=ORIGIN, headers={"Origin": ORIGIN}, timeout=15) as c:
        yield c


class Desk:
    """Seeding and the validation pump. ERP facts come from `facts` (a test may move a price)."""

    def __init__(self, settings, api):
        self.settings, self.api, self.facts = settings, api, ErpLive()

    def upload_case(self, *, quantity_2: bool = False, validate: bool = True) -> dict:
        po = po_number()
        data = make_pdf(po)
        r = self.api.post("/api/intakes", files={"file": ("po.pdf", data, "application/pdf")},
                          headers={"Idempotency-Key": f"b-{uuid.uuid4()}"})
        assert r.status_code == 201, r.text
        case_id = r.json()["case"]["case_id"]
        store = ObjectStore(self.settings)
        assert work_one(self.settings, store, stub(response(extraction(po, quantity_2=quantity_2))), BUDGET,
                        self.facts)
        if validate:
            assert self.pump() >= 1
        return {"case_id": case_id, "po": po, "pdf": data}

    def pump(self) -> int:
        """Run every queued validation now; returns how many ran."""
        ran = 0
        with connect(self.settings.database_url) as conn:
            conn.autocommit = True
            while (c := claim(conn)) is not None:
                process(conn, c, self.facts)
                ran += 1
        return ran

    def case(self, case_id: str) -> dict:
        return self.api.get(f"/api/cases/{case_id}").json()["case"]

    def sql(self, query: str, *args):
        with psycopg.connect(self.settings.database_url) as conn:
            return conn.execute(query, args).fetchall()


@pytest.fixture
def desk(app_settings, api):
    return Desk(app_settings, api)


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


class Watched:
    """A page with every CSP violation, page error and console error collected, from the page and its workers."""

    def __init__(self, page: Page):
        self.page = page
        self.violations: list[dict] = []
        self.errors: list[str] = []
        self.responses: list[tuple[int, str]] = []
        page.on("response", lambda r: self.responses.append((r.status, r.url)))
        page.expose_function("__harborViolation", lambda v: self.violations.append(v))
        page.add_init_script("""
            document.addEventListener('securitypolicyviolation', (e) => window.__harborViolation({
              directive: e.effectiveDirective, blocked: e.blockedURI, sample: e.sample, source: e.sourceFile }));
        """)
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.on("console", self._console)
        page.on("worker", lambda w: w.on("console", self._console))

    def _console(self, msg):
        text = msg.text
        if msg.type == "error" or "Content Security Policy" in text or "Trusted Type" in text:
            self.errors.append(f"console.{msg.type}: {text}")

    def clean(self, allow=()) -> None:
        errors = [e for e in self.errors if not any(a in e for a in allow)]
        assert not self.violations, self.violations
        assert not errors, errors


def open_page(browser, origin: str = ORIGIN) -> Watched:
    context = browser.new_context(base_url=origin, viewport={"width": 1500, "height": 1000})
    return Watched(context.new_page())


@pytest.fixture
def screen(browser, server):
    w = open_page(browser)
    yield w
    w.page.context.close()


@pytest.fixture
def viewer_screen(browser, server):
    w = open_page(browser, VIEWER_ORIGIN)
    yield w
    w.page.context.close()


def goto_case(w: Watched, case_id: str):
    """Open a case and wait until its three resources agree (the screen leaves refreshing)."""
    response = w.page.goto(f"/cases/{case_id}")
    w.page.wait_for_selector("main.case-screen[data-refreshing='false']", timeout=15000)
    return response


def settled(w: Watched, revision: int | None = None, timeout: int = 15000) -> None:
    """Wait until the screen leaves refreshing (at `revision`, if given). On a timeout, say what the screen showed
    and which answers it got, so a CI-only failure can be read from the log."""
    sel = "main.case-screen[data-refreshing='false']"
    if revision is not None:
        sel = f"main.case-screen[data-refreshing='false'][data-revision='{revision}']"
    try:
        w.page.wait_for_selector(sel, timeout=timeout)
    except PlaywrightTimeoutError:
        main = w.page.locator("main.case-screen")
        state = {k: main.get_attribute(f"data-{k}") for k in ("refreshing", "revision")} if main.count() else None
        alerts = w.page.locator("[role='alert'], .conflict, .error").all_inner_texts()
        raise AssertionError(f"screen not settled at revision {revision}: {state}; alerts {alerts}; "
                             f"last answers {w.responses[-12:]}; errors {w.errors}") from None


def corrupt_segment(settings, case_id: str, segment: str, text: str) -> None:
    """Test-only: damage one stored segment, as parser drift or a bad parse would. The immutability trigger is
    disabled inside this one transaction; application code has no such bypass."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("ALTER TABLE parsed_documents DISABLE TRIGGER parsed_documents_immutable")
        row = conn.execute("SELECT position, parser_version, document FROM parsed_documents WHERE case_id = %s",
                           (case_id,)).fetchone()
        doc = row[2]
        for seg in doc["segments"]:
            if seg["id"] == segment:
                seg["text"] = text
        conn.execute("UPDATE parsed_documents SET document = %s WHERE case_id = %s AND position = %s "
                     "AND parser_version = %s", (Jsonb(doc), case_id, row[0], row[1]))
        conn.execute("ALTER TABLE parsed_documents ENABLE TRIGGER parsed_documents_immutable")
