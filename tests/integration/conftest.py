"""Integration tests run against real Postgres and an S3-compatible store (compose.yaml).

Each session gets a fresh database and bucket. Without the services the tests are skipped locally, but CI sets
HARBOR_REQUIRE_INTEGRATION=1 so a missing service fails the run instead of silently skipping it.
"""

import dataclasses
import os
import uuid

import boto3
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from harbor import datasets
from harbor.api.app import create_app
from harbor.datasets import HttpSandboxControl, Observation, SeedAnswer
from harbor.db import connect, migrate
from harbor.settings import Settings
from harbor.storage import ObjectStore
from sandbox_erp.app import create_app as create_sandbox_app
from sandbox_erp.db import migrate as migrate_sandbox
from sandbox_erp.seed import sandbox_id

ADMIN_URL = os.environ.get("HARBOR_TEST_ADMIN_URL", "postgresql://harbor:harbor-local@127.0.0.1:55432/harbor")
SANDBOX_ADMIN_URL = os.environ.get("SANDBOX_TEST_ADMIN_URL",
                                   "postgresql://sandbox:sandbox-local@127.0.0.1:55433/sandbox")
S3_ENDPOINT = os.environ.get("HARBOR_TEST_S3_ENDPOINT", "http://127.0.0.1:57070")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "harbor")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "harbor-local-secret")


# The demo dataset (RC1-774). Each session database binds epoch 1 to BOOT_DATASET on a stand-in sandbox, so approval
# works from the start; modules with a real sandbox move to a fresh dataset through a Harbor reset (harbor_reset).
# Every real sandbox database of a session is cloned from one migrated template, so all share the template's
# identity row, as a restored sandbox does (ADR 0031 section 1), and the session's chain has one sandbox owner.
TEST_SANDBOX_ID = "test-sandbox"   # the stand-in's identity, for databases that never meet a real sandbox
TEST_RESET_TOKEN = "test-reset-token"
BOOT_DATASET = "harbor-test-ds"
_URL: list[str] = []


class FakeSandbox:
    """A stand-in for the sandbox's dataset control: compare-and-set in memory, or scripted answers."""

    def __init__(self, current: str | None, sandbox_id: str = TEST_SANDBOX_ID, answers: list | None = None):
        self.sandbox_id, self.current, self.answers, self.calls = sandbox_id, current, list(answers or []), []
        self.retired: set[str] = set()

    def observe(self) -> Observation:
        return Observation(self.sandbox_id, self.current)

    def seed(self, dataset: str, expect_current: str, owner: str) -> SeedAnswer:
        self.calls.append((dataset, expect_current, owner))
        if self.answers:
            answer = self.answers.pop(0)
            return answer(self, dataset) if callable(answer) else answer
        if dataset == self.current:
            return SeedAnswer("ALREADY_CURRENT", 200, self.sandbox_id, dataset)
        if dataset in self.retired:
            return SeedAnswer("RETIRED_FOREVER", 409, self.sandbox_id, self.current)
        if expect_current != self.current:
            return SeedAnswer("STALE", 409, self.sandbox_id, self.current)
        self.retired.add(self.current)
        self.current = dataset
        return SeedAnswer("SEEDED", 201, self.sandbox_id, dataset)


def bind_test_dataset(url: str, sandbox: str = TEST_SANDBOX_ID) -> None:
    """Bind a fresh test database's epoch 1 to BOOT_DATASET on a stand-in for sandbox `sandbox`, and make it the
    database that open_dataset() reads (in this process and its children)."""
    status, out = datasets.bind(url, FakeSandbox(BOOT_DATASET, sandbox), scope="harbor", owner_scope="harbor",
                                actor="dev:local", reason="test database bootstrap",
                                client_request_id=f"boot-{uuid.uuid4()}")
    assert status == 201, out
    _URL[:] = [url]
    os.environ["HARBOR_TEST_DATABASE_URL"] = url


def open_dataset(url: str | None = None) -> str:
    """The dataset open for approval in the session database: what live ERP facts name."""
    with connect(url or (_URL[0] if _URL else os.environ["HARBOR_TEST_DATABASE_URL"])) as conn:
        row = datasets.open_epoch(conn)
    assert row is not None, "no dataset epoch is open"
    return row["dataset"]


def owned_sandbox(sandbox_settings):
    """The same sandbox database, served with the reset-only credential for the test owner (ADR 0031)."""
    return dataclasses.replace(sandbox_settings, reset_owner="harbor:harbor", reset_token=TEST_RESET_TOKEN)


def sandbox_control(sandbox_settings) -> HttpSandboxControl:
    owned = owned_sandbox(sandbox_settings)
    return HttpSandboxControl("http://sandbox", owned.api_token, TEST_RESET_TOKEN,
                              client=TestClient(create_sandbox_app(owned)))


def harbor_reset(settings, sandbox_settings) -> str:
    """Move the session database to a fresh dataset that the real sandbox seeds, as an operator would: a Harbor reset,
    acknowledging what the sandbox reports when it is not the bound dataset (each module has its own sandbox)."""
    control = sandbox_control(sandbox_settings)
    observed = control.observe().current
    with connect(settings.database_url) as conn:
        head = datasets.head(conn)
    ack = observed if head is None or head["dataset"] != observed else None
    status, out = datasets.reset(settings.database_url, control, scope="harbor", owner_scope="harbor",
                                 actor="dev:local", reason="test: fresh destination dataset",
                                 client_request_id=f"test-reset-{uuid.uuid4()}", acknowledge_current=ack)
    assert status == 201, out
    return out["event"]["dataset"]


def _services_up() -> bool:
    try:
        for url in (ADMIN_URL, SANDBOX_ADMIN_URL):
            with psycopg.connect(url, connect_timeout=2):
                pass
        boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1").list_buckets()
        return True
    except Exception:  # any failure means the services are not reachable
        return False


def _require_services() -> None:
    if not _services_up():
        if os.environ.get("HARBOR_REQUIRE_INTEGRATION") == "1":
            pytest.fail("integration services unreachable (docker compose up -d --wait)")
        pytest.skip("integration services not running (docker compose up -d --wait)")


@pytest.fixture(scope="session")
def sandbox_template():
    """One migrated sandbox database per session (per xdist worker), never connected to after setup: the template each
    module's sandbox database is cloned from. Yields (database name, its sandbox identity)."""
    _require_services()
    name = f"sandbox_tmpl_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(SANDBOX_ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = SANDBOX_ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    migrate_sandbox(url)
    with psycopg.connect(url, row_factory=dict_row) as conn:
        identity = sandbox_id(conn)
    yield name, identity
    with psycopg.connect(SANDBOX_ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def new_sandbox_database(template: tuple[str, str]) -> str:
    """A sandbox database cloned from the session template (migrated, no dataset yet). Returns its URL."""
    name = f"sandbox_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(SANDBOX_ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template[0]}"')
    return SANDBOX_ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"


def drop_sandbox_database(url: str) -> None:
    with psycopg.connect(SANDBOX_ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{url.rsplit("/", 1)[1]}" WITH (FORCE)')


@pytest.fixture(scope="session")
def settings(sandbox_template):
    _require_services()
    name = f"harbor_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    migrate(url)
    bind_test_dataset(url, sandbox_template[1])
    bucket = f"harbor-test-{uuid.uuid4().hex[:8]}"
    boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1").create_bucket(Bucket=bucket)
    yield Settings(database_url=url, s3_bucket=bucket, s3_region="us-east-1", s3_endpoint_url=S3_ENDPOINT,
                   auth_mode="dev-local")
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def store(settings):
    return ObjectStore(settings)


SAME_ORIGIN = {"Origin": "http://testserver"}   # what a browser sends with a write from this site


@pytest.fixture
def client(settings, store):
    return TestClient(create_app(settings, store), headers=SAME_ORIGIN)


def count(settings, table: str) -> int:
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def seed_status(settings, case_id: str, status: str) -> None:
    """Test-only: put a case in a state no code path reaches yet (RC1-748 and RC1-764 add those transitions). The
    transition trigger is disabled inside this one transaction; other sessions never see it off, and application
    code has no such bypass (ADR 0019)."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("ALTER TABLE cases DISABLE TRIGGER cases_transition")
        conn.execute("UPDATE cases SET status = %s WHERE id = %s", (status, case_id))
        conn.execute("ALTER TABLE cases ENABLE TRIGGER cases_transition")
