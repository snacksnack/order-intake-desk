"""A committed case and its original survive restarting both local stores (compose volumes, not tmpfs)."""

import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from harbor.hashing import sha256_bytes
from harbor.storage import object_key

REPO = Path(__file__).resolve().parent.parent.parent
# Restarting Postgres and S3 drops every other connection: CI runs this alone, after the parallel pass.
pytestmark = pytest.mark.serial

PDF = (REPO / "fixtures" / "LF-01" / "WM-PO-24-0187.pdf").read_bytes()


def _compose(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "compose", *args], cwd=REPO, capture_output=True, text=True, timeout=180)


@pytest.fixture
def compose():
    if shutil.which("docker") is None or _compose("ps", "--services", "--status", "running").returncode != 0:
        if os.environ.get("HARBOR_REQUIRE_INTEGRATION") == "1":
            pytest.fail("docker compose is required to restart the stores")
        pytest.skip("docker compose not available")


def test_case_and_original_survive_restarting_both_stores(compose, client, store):
    doc = PDF + f"\n% restart {uuid.uuid4()}\n".encode()   # new bytes: a repeat would not be a new case (RC1-745)
    r = client.post("/api/intakes", files={"file": ("po.pdf", doc, "application/pdf")},
                    headers={"Idempotency-Key": f"restart-{uuid.uuid4()}"})
    assert r.status_code == 201
    case = r.json()["case"]

    restarted = _compose("restart", "postgres", "s3")
    assert restarted.returncode == 0, restarted.stderr
    deadline = time.monotonic() + 90
    while client.get("/readyz").status_code != 200:
        assert time.monotonic() < deadline, "stores did not come back"
        time.sleep(1)

    after = client.get(f"/api/cases/{case['case_id']}").json()["case"]
    assert after == case
    assert sha256_bytes(store.get(object_key(case["artifacts"][0]["sha256"]))) == case["artifacts"][0]["sha256"]
