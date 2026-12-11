"""Write the review screen's contract fixtures: real API answers from one scripted case, normalized (RC1-760).

    uv run python scripts/gen_web_fixtures.py [--check]

Runs the API in-process (dev-local, reviewer + approver) against a fresh database and bucket on the compose services,
with a stubbed extraction and ERP-shaped test facts: no model call. Every answer the screen's component tests use is
captured from that run, so the TypeScript contracts are checked against what the server really sends
(web/src/api/contract.test.ts assigns each fixture to its type; `tsc` fails on drift).

Deterministic: the PDF and PO are fixed; UUIDs, SHA-256 values and presigned URLs are replaced by stable placeholders
in order of first appearance (a placeholder hash is still 64 lowercase hex). A timestamp becomes a fixed base plus
its offset from the run's first timestamp rounded to whole minutes: the run takes seconds, so its own times collapse
to the base, while a deadline such as `facts_expire_at` (300 s after the facts) keeps its distance. Measured ages
(`*_age_seconds`) are rounded to whole seconds. `--check` fails if any file would change.
Needs the compose services; CI runs it in the job that has them.
"""

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import psycopg
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harbor.api.app import create_app  # noqa: E402
from harbor.db import connect, migrate  # noqa: E402
from harbor.settings import Settings  # noqa: E402
from harbor.storage import ObjectStore  # noqa: E402
from harbor.validation_jobs import claim, process  # noqa: E402
from harbor.worker import work_one  # noqa: E402
from tests.browser.docs import extraction, make_pdf  # noqa: E402
from tests.integration.conftest import bind_test_dataset  # noqa: E402
from tests.integration.test_approval import ErpLive  # noqa: E402
from tests.integration.test_worker import BUDGET, stub  # noqa: E402
from tests.test_extraction import response  # noqa: E402

OUT = ROOT / "web" / "test-fixtures"
ADMIN_URL = os.environ.get("HARBOR_TEST_ADMIN_URL", "postgresql://harbor:harbor-local@127.0.0.1:55432/harbor")
S3_ENDPOINT = os.environ.get("HARBOR_TEST_S3_ENDPOINT", "http://127.0.0.1:57070")
ORIGIN = "http://testserver"
PO = "WM-PO-FIXTURE1"
PO_LINES = "WM-PO-FIXTURE2"     # the line-edit case (RC1-763): another PO, so the two cases never link

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_SHA_PREFIX = re.compile(r"\b[0-9a-f]{64}\b")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(\+00:00|Z)$")
BASE_TIME = datetime(2026, 1, 1, tzinfo=UTC)


class Normalizer:
    def __init__(self):
        self.uuids: dict[str, str] = {}
        self.shas: dict[str, str] = {}
        self.times: dict[str, str] = {}

    def _uuid(self, m: re.Match) -> str:
        return self.uuids.setdefault(m.group(0), f"00000000-0000-4000-8000-{len(self.uuids) + 1:012d}")

    def _sha(self, value: str) -> str:
        return self.shas.setdefault(value, hashlib.sha256(f"fixture-{len(self.shas) + 1}".encode()).hexdigest())

    def _key(self, key: str) -> str:
        return _UUID.sub(self._uuid, key)   # segment locations are keyed by case id

    def _time(self, value: str) -> str:
        return self.times.get(value, value)

    def __call__(self, node, key: str = ""):
        if isinstance(node, dict):
            return {self._key(k): self(v, k) for k, v in node.items()}
        if isinstance(node, float) and key.endswith("age_seconds"):
            return float(round(node))
        if isinstance(node, list):
            return [self(v) for v in node]
        if isinstance(node, str):
            if node.startswith(("http://", "https://")) and "X-Amz-Signature" in node:
                return "https://store.invalid/originals/fixture?X-Amz-Signature=fixture"
            if _SHA.match(node):
                return self._sha(node)
            if _TIME.match(node):
                return self._time(node)
            node = _SHA_PREFIX.sub(lambda m: self._sha(m.group(0)), node)
            return _UUID.sub(self._uuid, node)
        return node


def _times_in_order(normalizer: Normalizer, captured: dict) -> None:
    """Placeholder times: the base plus each time's offset from the first one, rounded to whole minutes."""
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and _TIME.match(node):
            found.add(node)
    walk(captured)
    parsed = {v: datetime.fromisoformat(v.replace("Z", "+00:00")) for v in found}
    first = min(parsed.values())
    for value, t in parsed.items():
        minutes = round((t - first).total_seconds() / 60)
        normalizer.times[value] = (BASE_TIME + timedelta(minutes=minutes)).isoformat()


class Run:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = TestClient(create_app(settings, ObjectStore(settings)), headers={"Origin": ORIGIN})
        self.facts = ErpLive()
        self.captured: dict[str, object] = {}

    def keep(self, name: str, status: int, body) -> None:
        self.captured[name] = {"status": status, "body": body}

    def get(self, name: str, path: str):
        r = self.client.get(path)
        assert r.status_code == 200, (path, r.text)
        self.keep(name, r.status_code, r.json())
        return r.json()

    def post(self, name: str | None, path: str, body: dict, expect: int):
        r = self.client.post(path, json=body)
        assert r.status_code == expect, (path, r.status_code, r.text)
        if name:
            self.keep(name, r.status_code, r.json())
        return r.json()

    def pump(self) -> None:
        with connect(self.settings.database_url) as conn:
            conn.autocommit = True
            while (c := claim(conn)) is not None:
                process(conn, c, self.facts)


def scenario(run: Run) -> None:
    data = make_pdf(PO, ref="contract-fixture")
    r = run.client.post("/api/intakes", files={"file": ("po.pdf", data, "application/pdf")},
                        headers={"Idempotency-Key": "fixture-intake-0001"})
    assert r.status_code == 201, r.text
    case_id = r.json()["case"]["case_id"]
    assert work_one(run.settings, ObjectStore(run.settings), stub(response(extraction(PO))), BUDGET, run.facts)
    run.pump()
    base = f"/api/cases/{case_id}"

    case = run.get("case_blocked", base)["case"]
    run.post("error_line_edits_disabled", f"{base}/revisions",
             {"revision": 1, "corrections": [{"kind": "remove_line", "basis": "instruction", "line": 2,
                                              "reason": "The buyer cancelled it.",
                                              "evidence": [{"note": "Buyer, by phone"}]}]}, 422)
    run.get("evidence_r1", f"{base}/evidence?revision=1")
    run.get("sources", f"{base}/sources")
    run.get("approval_blocked", f"{base}/approval")
    run.get("reference_v1", f"/api/reference/{case['revision']['rule_versions']['reference']}")
    run.get("me", "/api/me")
    sha = case["artifacts"][0]["sha256"]
    run.post("link", f"{base}/originals/{sha}/link", {}, 200)

    fix = {"kind": "set_field", "basis": "transcription", "field": "quantity", "line": 2, "value": "3",
           "reason": "The document shows 3 boxes.",
           "evidence": [{"artifact": sha, "segment": "a1.p1.l7.c3", "quote": "3"}]}
    run.post("revision_201", f"{base}/revisions", {"revision": 1, "corrections": [fix]}, 201)
    run.get("case_pending", base)
    run.get("approval_pending", f"{base}/approval")
    stale = {**fix, "value": "4", "reason": "A second reviewer's reading."}
    stale["evidence"] = [{"artifact": sha, "segment": "a1.p1.l7.c3", "quote": "3"}]
    run.post("error_stale_revision", f"{base}/revisions", {"revision": 1, "corrections": [stale]}, 409)
    run.post("error_validation_pending", f"{base}/approve",
             {"revision": 2, "report_id": 1, "payload_sha256": "0" * 64, "client_request_id": "fixture-approve-0"},
             409)
    run.pump()

    run.get("case_cleared", base)
    run.get("evidence_r2", f"{base}/evidence?revision=2")
    run.post("revalidate_202", f"{base}/revalidate", {"revision": 2}, 202)
    run.get("case_revalidating", base)
    run.pump()
    run.get("case_ready", base)
    run.get("evidence_ready", f"{base}/evidence?revision=2")
    ready = run.get("approval_ready", f"{base}/approval")
    report = ready["report"]["id"]
    sent = {"revision": 2, "report_id": report, "payload_sha256": ready["payload_sha256"],
            "client_request_id": "fixture-approve-0001"}
    run.post("error_report_superseded", f"{base}/approve", {**sent, "report_id": report - 1,
                                                           "client_request_id": "fixture-approve-0002"}, 409)
    run.post("error_payload_changed", f"{base}/approve", {**sent, "payload_sha256": "f" * 64,
                                                         "client_request_id": "fixture-approve-0003"}, 409)
    run.post("approve_201", f"{base}/approve", sent, 201)
    run.post("approve_replay_200", f"{base}/approve", sent, 200)
    run.post("error_request_id_reused", f"{base}/approve", {**sent, "revision": 1}, 409)
    run.get("case_approved", base)
    run.get("approval_approved", f"{base}/approval")
    run.post("error_case_frozen", f"{base}/revisions", {"revision": 2, "corrections": [fix]}, 409)


def line_edit_scenario(run: Run) -> None:
    """A second case with line edits enabled (RC1-763, ADR 0027): an instruction removal and an instruction add in
    one revision, the case after validation, and a stale writer told the line went."""
    data = make_pdf(PO_LINES, ref="contract-fixture-lines")
    r = run.client.post("/api/intakes", files={"file": ("po.pdf", data, "application/pdf")},
                        headers={"Idempotency-Key": "fixture-intake-0002"})
    assert r.status_code == 201, r.text
    case_id = r.json()["case"]["case_id"]
    assert work_one(run.settings, ObjectStore(run.settings), stub(response(extraction(PO_LINES))), BUDGET, run.facts)
    run.pump()
    base = f"/api/cases/{case_id}"
    note = [{"note": "Buyer, by phone"}]
    edits = [{"kind": "remove_line", "basis": "instruction", "line": 2, "reason": "The buyer cancelled the pens.",
              "evidence": note},
             {"kind": "add_line", "basis": "instruction", "reason": "The buyer added a carton of 24 lb paper.",
              "fields": {"item_code": "PAP-1002", "quantity": "1", "unit": "carton"}, "evidence": note}]
    run.post("revision_line_edits_201", f"{base}/revisions", {"revision": 1, "corrections": edits}, 201)
    late = {"kind": "set_field", "basis": "instruction", "field": "quantity", "line": 2, "value": "3",
            "reason": "A second reviewer's reading.", "evidence": note}
    run.post("error_stale_line_removed", f"{base}/revisions", {"revision": 1, "corrections": [late]}, 409)
    run.pump()
    run.get("case_line_edits", base)
    # RC1-769: the screen's other two reads for this revision, and what a correction to the removed line gets once
    # the reviewer is on the current revision (the tray holds it back first; the server refuses it regardless).
    run.get("evidence_line_edits", f"{base}/evidence?revision=2")
    run.get("approval_line_edits", f"{base}/approval")
    run.post("error_line_removed", f"{base}/revisions", {"revision": 2, "corrections": [late]}, 422)


def generate() -> dict[str, str]:
    name = f"harbor_fixture_{uuid.uuid4().hex[:8]}"
    bucket = f"harbor-fixture-{uuid.uuid4().hex[:8]}"
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "harbor")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "harbor-local-secret")
    s3 = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1")
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        url = ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
        migrate(url)
        bind_test_dataset(url)   # the demo dataset the scenario's facts name (RC1-774)
        s3.create_bucket(Bucket=bucket)
        settings = Settings(database_url=url, s3_bucket=bucket, s3_region="us-east-1", s3_endpoint_url=S3_ENDPOINT,
                            auth_mode="dev-local", dev_roles=("reviewer", "approver"))
        run = Run(dataclasses.replace(settings))
        scenario(run)
        lines = Run(dataclasses.replace(settings, line_edits=True))
        line_edit_scenario(lines)
        run.captured.update(lines.captured)
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        for obj in s3.list_objects_v2(Bucket=bucket).get("Contents", []) if _exists(s3, bucket) else []:
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
        if _exists(s3, bucket):
            s3.delete_bucket(Bucket=bucket)
    normalizer = Normalizer()
    _times_in_order(normalizer, run.captured)
    return {f"{k}.json": json.dumps(normalizer(v), indent=2, sort_keys=True) + "\n"
            for k, v in sorted(run.captured.items())}


def _exists(s3, bucket: str) -> bool:
    try:
        s3.head_bucket(Bucket=bucket)
        return True
    except Exception:  # missing or unreachable: nothing to clean
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="fail if any fixture would change")
    args = parser.parse_args()
    files = generate()
    if args.check:
        stale = [n for n, text in files.items() if not (OUT / n).is_file() or (OUT / n).read_text() != text]
        extra = sorted(p.name for p in OUT.glob("*.json") if p.name not in files)
        if stale or extra:
            print(f"web fixtures out of date: {stale + extra}; run scripts/gen_web_fixtures.py")
            return 1
        print(f"web fixtures up to date ({len(files)} files)")
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    for p in OUT.glob("*.json"):
        if p.name not in files:
            p.unlink()
    for n, text in files.items():
        (OUT / n).write_text(text)
    print(f"wrote {len(files)} fixtures to {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
