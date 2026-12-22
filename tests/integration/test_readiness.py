"""Readiness is bounded and sanitized; liveness never touches a dependency (RC1-863).

Dead endpoints use port 9 on loopback (nothing listens there), so a probe fails with a refused connection
immediately and the timeout bounds are the worst case, not the test's running time.
"""

import dataclasses
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.db import migrate
from harbor.storage import READY_TIMEOUT_S, ObjectStore
from sandbox_erp.app import create_app as create_sandbox_app
from sandbox_erp.db import migrate as migrate_sandbox
from sandbox_erp.settings import SandboxSettings
from tests.integration.conftest import ADMIN_URL, SANDBOX_ADMIN_URL, _require_services

DEAD_PG = "postgresql://nobody:nothing@127.0.0.1:9/nowhere"
DEAD_S3 = "http://127.0.0.1:9"


@pytest.fixture()
def fresh_db():
    """An empty database of its own: these tests manipulate schema_migrations, which no shared database allows."""
    _require_services()
    name = f"harbor_ready_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    yield ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_ready_app_reports_every_check(client):
    answer = client.get("/readyz")
    assert answer.status_code == 200
    assert answer.json() == {"database": True, "object_store": True, "schema": True}


def test_dead_database_is_a_sanitized_503(settings, store):
    app = create_app(dataclasses.replace(settings, database_url=DEAD_PG), store)
    answer = TestClient(app).get("/readyz")
    assert answer.status_code == 503
    assert answer.json() == {"database": False, "object_store": True, "schema": False}


def test_dead_object_store_is_bounded_and_sanitized(settings):
    """The regression RC1-863 fixes: a transport failure is not a ClientError, and the data client's default
    timeouts and retries would stall the probe for minutes. Now it is a prompt, value-free 503."""
    dead_store = ObjectStore(dataclasses.replace(settings, s3_endpoint_url=DEAD_S3))
    app = create_app(settings, dead_store)
    t0 = time.monotonic()
    answer = TestClient(app).get("/readyz")
    assert time.monotonic() - t0 < READY_TIMEOUT_S + 5
    assert answer.status_code == 503
    assert answer.json() == {"database": True, "object_store": False, "schema": True}


def test_unmigrated_database_is_not_ready(settings, store, fresh_db):
    app = create_app(dataclasses.replace(settings, database_url=fresh_db), store)
    answer = TestClient(app).get("/readyz")
    assert answer.status_code == 503
    assert answer.json() == {"database": True, "object_store": True, "schema": False}


def test_missing_required_migration_fails_readiness(settings, store, fresh_db):
    applied = migrate(fresh_db)
    with psycopg.connect(fresh_db) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE name = %s", (applied[-1],))
    answer = TestClient(create_app(dataclasses.replace(settings, database_url=fresh_db), store)).get("/readyz")
    assert answer.status_code == 503
    assert answer.json() == {"database": True, "object_store": True, "schema": False}


def test_newer_database_stays_ready(settings, store, fresh_db):
    """The rollback window: a database migrated further than this build keeps the build ready."""
    migrate(fresh_db)
    with psycopg.connect(fresh_db) as conn:
        conn.execute("INSERT INTO schema_migrations (name) VALUES ('9999_from_a_newer_build.sql')")
    answer = TestClient(create_app(dataclasses.replace(settings, database_url=fresh_db), store)).get("/readyz")
    assert answer.status_code == 200


def test_healthz_never_touches_a_dependency(settings):
    dead = dataclasses.replace(settings, database_url=DEAD_PG, s3_endpoint_url=DEAD_S3)
    app = create_app(dead, ObjectStore(dead))
    t0 = time.monotonic()
    answer = TestClient(app).get("/healthz")
    assert time.monotonic() - t0 < 1
    assert answer.status_code == 200
    assert answer.json() == {"ok": True}


def test_ready_probe_client_is_bounded(settings):
    config = ObjectStore(settings)._ready_client.meta.config
    assert config.connect_timeout == READY_TIMEOUT_S
    assert config.read_timeout == READY_TIMEOUT_S
    assert config.retries["total_max_attempts"] == 1   # botocore's normal form of max_attempts: 0 retries


# --- sandbox ERP ------------------------------------------------------------------------------------------------


def sandbox_app(database_url: str):
    return create_sandbox_app(SandboxSettings(database_url=database_url, api_token="t", admin_token="a",
                                              faults_enabled=False))


@pytest.fixture()
def fresh_sandbox_db():
    _require_services()
    name = f"sandbox_ready_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(SANDBOX_ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    yield SANDBOX_ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(SANDBOX_ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_sandbox_ready_after_migrate(fresh_sandbox_db):
    migrate_sandbox(fresh_sandbox_db)
    answer = TestClient(sandbox_app(fresh_sandbox_db)).get("/readyz")
    assert answer.status_code == 200
    assert answer.json() == {"database": True, "schema": True}


def test_sandbox_unmigrated_database_is_not_ready(fresh_sandbox_db):
    answer = TestClient(sandbox_app(fresh_sandbox_db)).get("/readyz")
    assert answer.status_code == 503
    assert answer.json() == {"database": True, "schema": False}


def test_sandbox_dead_database_is_a_sanitized_503():
    _require_services()
    answer = TestClient(sandbox_app(DEAD_PG)).get("/readyz")
    assert answer.status_code == 503
    assert answer.json() == {"database": False, "schema": False}


def test_sandbox_healthz_never_touches_a_dependency():
    answer = TestClient(sandbox_app(DEAD_PG)).get("/healthz")
    assert answer.status_code == 200
    assert answer.json() == {"ok": True}
