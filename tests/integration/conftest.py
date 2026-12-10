"""Integration tests run against real Postgres and an S3-compatible store (compose.yaml).

Each session gets a fresh database and bucket. Without the services the tests are skipped locally, but CI sets
HARBOR_REQUIRE_INTEGRATION=1 so a missing service fails the run instead of silently skipping it.
"""

import os
import uuid

import boto3
import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.db import migrate
from harbor.settings import Settings
from harbor.storage import ObjectStore

ADMIN_URL = os.environ.get("HARBOR_TEST_ADMIN_URL", "postgresql://harbor:harbor-local@127.0.0.1:55432/harbor")
S3_ENDPOINT = os.environ.get("HARBOR_TEST_S3_ENDPOINT", "http://127.0.0.1:57070")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "harbor")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "harbor-local-secret")


def _services_up() -> bool:
    try:
        with psycopg.connect(ADMIN_URL, connect_timeout=2):
            pass
        boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1").list_buckets()
        return True
    except Exception:  # any failure means the services are not reachable
        return False


@pytest.fixture(scope="session")
def settings():
    if not _services_up():
        if os.environ.get("HARBOR_REQUIRE_INTEGRATION") == "1":
            pytest.fail("integration services unreachable (docker compose up -d --wait)")
        pytest.skip("integration services not running (docker compose up -d --wait)")
    name = f"harbor_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    migrate(url)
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
