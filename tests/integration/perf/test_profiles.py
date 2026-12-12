"""NF-02 performance profiles (RC1-751, ADR 0034 section 6). No model calls, no spend.

Collected only with HARBOR_PERF=1 (tests/conftest.py): timing on a shared CI runner would measure the runner. These
are local profiles on the machine recorded in the result, not production capacity. Each profile writes its samples'
summary to eval/results/perf/<label>.json; the proposed targets are printed next to the measured values, never in
their place.

    HARBOR_PERF=1 uv run pytest tests/integration/perf -q -s

- validation: a 100-line draft built from the reference catalog (generated, not held out), facts fetched before the
  clock starts. Timed as the pure resolve + validate call, and as the validate job (claim, facts, report, commit).
- detail API: 1,000 cases seeded through intake with a stubbed extractor, served by uvicorn in its own process (one
  worker, as deployed). 10 clients each make 300 requests across the four reads the review screen makes.
- inbox API: no endpoint exists (RC1-756); recorded as not measurable.
- burst intake: 50 concurrent PDF uploads with no worker running; latency to 201, then every case is durable.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import json
import os
import platform
import random
import socket
import statistics
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest

from harbor.reference import load_reference
from harbor.resolution import resolve
from harbor.revisions import revalidate
from harbor.validation import SnapshotFacts, validate
from harbor.worker import work_one
from tests.integration.test_corrections import order, text_for, validate_next
from tests.integration.test_worker import BUDGET, SNAPSHOT, paste, stub
from tests.test_extraction import F, ev, response

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "eval" / "results" / "perf"
LABEL = os.environ.get("HARBOR_PERF_LABEL") or f"rc1-751-perf-{datetime.now(UTC):%Y%m%dT%H%M%S}"
RESULTS: dict = {}
REF = load_reference("v1")
ACCOUNT, SHIP_TO = "WM-20417", "200 Wharf Street, Suite 1400, Port Calder, MA 01999"
WARMUP, PURE_RUNS, JOB_RUNS = 20, 500, 200
CASES, CLIENTS, REQUESTS_PER_CLIENT, BURST = 1000, 10, 300, 50


def summary(samples_s: list[float]) -> dict:
    ms = sorted(s * 1000 for s in samples_s)
    q = statistics.quantiles(ms, n=100, method="inclusive")
    return {"n": len(ms), "p50_ms": round(q[49], 2), "p95_ms": round(q[94], 2), "p99_ms": round(q[98], 2),
            "max_ms": round(ms[-1], 2)}


def record(name: str, result: dict) -> None:
    RESULTS[name] = result
    print(f"\n{name}: {json.dumps(result)}")


@pytest.fixture(scope="module", autouse=True)
def write_results():
    yield
    OUT.mkdir(parents=True, exist_ok=True)
    pg = subprocess.run(["docker", "compose", "exec", "-T", "postgres", "postgres", "--version"], cwd=ROOT,
                        capture_output=True, text=True).stdout.strip()
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    doc = {"label": LABEL, "measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "commit": commit,
           "machine": {"platform": platform.platform(), "machine": platform.machine(), "cpus": os.cpu_count(),
                       "python": sys.version.split()[0], "postgres": pg or "unknown",
                       "services": "compose.yaml on the same machine"},
           "note": "Local profile, not production capacity. No model calls.", "profiles": RESULTS}
    (OUT / f"{LABEL}.json").write_text(json.dumps(doc, indent=2) + "\n")


# --- validation ------------------------------------------------------------------------------------------------------

def hundred_lines() -> tuple[str, dict]:
    """A 100-line order for the law firm, priced from its price list, as pasted text and as the model's draft."""
    priced = [p for p in REF.prices if p.customer_id == "CUS-1001"][:100]
    assert len(priced) == 100
    head = [f"PO Number: PERF-{uuid.uuid4().hex[:8]}", f"Account: {ACCOUNT}", f"Ship to: {SHIP_TO}"]
    body = [f"2 {p.price_unit} {p.sku} @ ${p.unit_price}" for p in priced]
    text = "\n".join(head + body) + "\n"
    header = {k: F() for k in ("buyer_name", "buyer_account", "po_number", "po_date", "requested_date", "ship_to",
                               "bill_to", "stated_subtotal", "currency")}
    header["po_number"] = F("present", head[0].split(": ")[1], [ev("a1.l1", head[0])])
    header["buyer_account"] = F("present", ACCOUNT, [ev("a1.l2", ACCOUNT)])
    header["ship_to"] = F("present", SHIP_TO, [ev("a1.l3", SHIP_TO)])
    lines = []
    for i, p in enumerate(priced, start=4):
        seg = f"a1.l{i}"
        ln = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
        ln["item_code"] = F("present", p.sku, [ev(seg, p.sku)])
        ln["quantity"] = F("present", "2", [ev(seg, f"2 {p.price_unit}")])
        ln["unit"] = F("present", p.price_unit, [ev(seg, p.price_unit)])
        ln["unit_price"] = F("present", f"${p.unit_price}", [ev(seg, f"${p.unit_price}")])
        lines.append(ln)
    return text, {"header": header, "lines": lines, "charges": [], "instructions_in_document": []}


def test_validation_of_a_100_line_draft_pure():
    _, draft = hundred_lines()
    resolution = resolve(REF, draft)
    facts = SnapshotFacts(REF).fetch(resolution.customer.customer_id, [ln.sku for ln in resolution.lines if ln.sku])
    at = facts.observed_at + timedelta(seconds=1)

    def once():
        r = resolve(REF, draft)
        return validate(REF, {"draft": draft, "resolution": r.to_json()}, facts, at)

    for _ in range(WARMUP):
        once()
    samples = []
    for _ in range(PURE_RUNS):
        t = time.perf_counter()
        report = once()
        samples.append(time.perf_counter() - t)
    assert len(report.order["lines"]) == 100
    record("validation_pure", {**summary(samples), "lines": 100, "target_p95_ms": 2000, "target": "proposed",
                               "scope": "resolve + validate, facts fetched before timing"})


def test_validation_job_of_a_100_line_draft(client, settings, store):
    text, draft = hundred_lines()
    case_id = paste(client, text, unique=False)
    assert work_one(settings, store, stub(response(draft)), BUDGET, SNAPSHOT)
    samples = []
    for i in range(WARMUP + JOB_RUNS):
        if i:
            revalidate(settings.database_url, case_id, expected_revision=1, actor="dev:local")
        t = time.perf_counter()
        report_id = validate_next(settings, SNAPSHOT)
        if i >= WARMUP:
            samples.append(time.perf_counter() - t)
    assert report_id
    record("validation_job", {**summary(samples), "lines": 100, "target_p95_ms": 2000, "target": "proposed",
                              "scope": "claim, snapshot facts, resolve, validate, store report, commit"})


# --- the API under load ----------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def server(settings):
    """The API under uvicorn in its own process, one worker, dev-local identity."""
    env = {**os.environ, "HARBOR_DATABASE_URL": settings.database_url, "HARBOR_S3_BUCKET": settings.s3_bucket,
           "HARBOR_S3_ENDPOINT_URL": settings.s3_endpoint_url, "HARBOR_AUTH_MODE": "dev-local",
           "HARBOR_DEV_ROLES": "reviewer"}
    with socket_port() as port:
        pass
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "harbor.api.app:create_app",
                             "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
                            cwd=ROOT, env=env)
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        assert time.monotonic() < deadline and proc.poll() is None, "server did not start"
        time.sleep(0.1)
    yield base
    proc.terminate()
    proc.wait(10)


class socket_port:
    """An ephemeral port, released before uvicorn binds it."""

    def __enter__(self) -> int:
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        return self.s.getsockname()[1]

    def __exit__(self, *exc):
        self.s.close()


def seeded_cases(client, settings, store, n: int) -> list[str]:
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET state = 'done' WHERE state IN ('queued', 'running', 'retry_scheduled')")
    ids = []
    for _ in range(n):
        po = f"WM-{uuid.uuid4().hex[:8]}"
        ids.append(paste(client, text_for(po)))
        assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
        validate_next(settings, SNAPSHOT)
    return ids


def test_detail_api_with_10_reviewers_and_1000_cases(client, settings, store, server):
    with psycopg.connect(settings.database_url) as conn:
        have = conn.execute("SELECT count(*) FROM cases").fetchone()[0]
    ids = seeded_cases(client, settings, store, max(0, CASES - have))
    with psycopg.connect(settings.database_url) as conn:
        retained = conn.execute("SELECT count(*) FROM cases").fetchone()[0]
        ids = [str(r[0]) for r in conn.execute("SELECT id FROM cases").fetchall()]
    assert retained >= CASES
    reads = ("", "/evidence", "/sources", "/timeline")
    samples: list[float] = []
    statuses: dict[int, int] = {}
    lock = threading.Lock()

    def reviewer(seed: int) -> None:
        rnd = random.Random(seed)
        mine, codes = [], {}
        with httpx.Client(base_url=server, timeout=30) as c:
            for i in range(REQUESTS_PER_CLIENT):
                path = f"/api/cases/{rnd.choice(ids)}{reads[i % len(reads)]}"
                t = time.perf_counter()
                r = c.get(path)
                mine.append(time.perf_counter() - t)
                codes[r.status_code] = codes.get(r.status_code, 0) + 1
        with lock:
            samples.extend(mine)
            for k, v in codes.items():
                statuses[k] = statuses.get(k, 0) + v

    threads = [threading.Thread(target=reviewer, args=(s,)) for s in range(CLIENTS)]
    start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - start
    assert statuses == {200: CLIENTS * REQUESTS_PER_CLIENT}, statuses
    record("detail_api", {**summary(samples), "clients": CLIENTS, "retained_cases": retained,
                          "reads": ["case", "evidence", "sources", "timeline"], "wall_s": round(wall, 2),
                          "target_p95_ms": 500, "target": "proposed",
                          "scope": "client-side latency, uvicorn one worker, local Postgres and S3"})
    record("inbox_api", {"n": 0, "measurable": False, "reason": "no inbox endpoint (RC1-756)",
                         "target_p95_ms": 500, "target": "proposed"})


def test_burst_intake_of_50_pdfs(settings, server):
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET state = 'done' WHERE state IN ('queued', 'running', 'retry_scheduled')")
    base_pdf = (ROOT / "fixtures" / "LF-01" / "WM-PO-24-0187.pdf").read_bytes()
    samples: list[float] = []
    answers: list[tuple[int, str | None]] = []
    lock = threading.Lock()
    go = threading.Event()

    def send(i: int) -> None:
        data = base_pdf + f"\n%perf-{uuid.uuid4()}\n".encode()   # distinct bytes, same document
        with httpx.Client(base_url=server, timeout=60) as c:
            go.wait()
            t = time.perf_counter()
            r = c.post("/api/intakes", files={"file": (f"burst-{i}.pdf", data, "application/pdf")},
                       headers={"Idempotency-Key": f"burst-{uuid.uuid4()}", "Origin": server})
            took = time.perf_counter() - t
        with lock:
            samples.append(took)
            answers.append((r.status_code, r.json().get("case", {}).get("case_id") if r.status_code == 201 else None))

    threads = [threading.Thread(target=send, args=(i,)) for i in range(BURST)]
    for t in threads:
        t.start()
    start = time.perf_counter()
    go.set()
    for t in threads:
        t.join()
    wall = time.perf_counter() - start
    assert [s for s, _ in answers] == [201] * BURST, answers
    created = {c for _, c in answers}
    with psycopg.connect(settings.database_url) as conn:
        durable = conn.execute("SELECT count(*) FROM cases c JOIN jobs j ON j.case_id = c.id "
                               "WHERE c.id = ANY(%s::uuid[]) AND j.state = 'queued'", (list(created),)).fetchone()[0]
    assert durable == BURST
    record("burst_intake", {**summary(samples), "requests": BURST, "durable_and_queued": durable,
                            "wall_s": round(wall, 2), "target": "none stated in the PRD",
                            "scope": "concurrent PDF uploads to 201, no worker running"})
