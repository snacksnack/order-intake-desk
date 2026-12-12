"""Restoring Harbor's database from a backup (RC1-784, ADR 0035; PRD NF-01, NF-09, AT-34) against real Postgres, S3
and the sandbox ERP.

The backup is a real `pg_dump -Fc` and the restore a real `pg_restore`, both run in the compose Postgres container so
client and server versions match. Each test has its own Harbor database (cloned from a migrated template) and restores
into new, uniquely named databases, so the module is xdist-safe and restarts no service. The sandbox is never
restored: it is the destination truth. "One order" and "no request" are read from the sandbox's own tables, never from
Harbor's status, and a restored status is never taken as proof of anything.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import os
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import boto3
import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import datasets, restore, submit_worker
from harbor.api.app import create_app
from harbor.db import connect, migrate
from harbor.settings import Settings
from harbor.storage import ObjectStore
from harbor.timeline import collect
from harbor.worker import work_one
from tests.integration.conftest import (
    ADMIN_URL,
    BOOT_DATASET,
    S3_ENDPOINT,
    SAME_ORIGIN,
    FakeSandbox,
    _require_services,
)
from tests.integration.test_approval import approver_settings  # noqa: F401
from tests.integration.test_corrections import order, text_for
from tests.integration.test_dispatch_pause import pause
from tests.integration.test_sandbox_erp import http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import exactly_one_order, resume
from tests.integration.test_submit_worker import (  # noqa: F401
    approve,
    destination,
    erp,
    fault,
    fresh_dataset,
    intent_of,
)
from tests.integration.test_worker import BUDGET, SNAPSHOT, paste, stub
from tests.test_extraction import response

REPO = Path(__file__).resolve().parent.parent.parent
_CREATED: list[str] = []


# --- databases --------------------------------------------------------------------------------------------------------

def _db_url(name: str) -> str:
    return ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"


def _create(name: str, template: str | None = None) -> str:
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"' + (f' TEMPLATE "{template}"' if template else ""))
    _CREATED.append(name)
    return _db_url(name)


def _drop(name: str) -> None:
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _in_postgres(*args: str, stdin: bytes | None = None) -> bytes:
    """A Postgres client tool, run in the compose container: the same major version as the server."""
    r = subprocess.run(["docker", "compose", "exec", "-T", "postgres", *args], cwd=REPO, input=stdin,
                       capture_output=True)
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    return r.stdout


def _docker_postgres() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "compose", "exec", "-T", "postgres", "pg_dump", "--version"], cwd=REPO,
                          capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def harbor_template(sandbox_template):
    _require_services()
    if not _docker_postgres():
        if os.environ.get("HARBOR_REQUIRE_INTEGRATION") == "1":
            pytest.fail("the restore drill needs pg_dump in the compose postgres container (docker compose up)")
        pytest.skip("the restore drill needs docker compose's postgres container")
    name = f"harbor_rtmpl_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    migrate(_db_url(name))
    yield name
    _drop(name)


@pytest.fixture
def settings(harbor_template, sandbox_template):
    """This test's own Harbor database, bound like a session database (epoch 1 on the session sandbox's identity).
    Every database the test restores into is dropped with it."""
    start = len(_CREATED)
    url = _create(f"harbor_drill_{uuid.uuid4().hex[:8]}", harbor_template)
    status, out = datasets.bind(url, FakeSandbox(BOOT_DATASET, sandbox_template[1]), scope="harbor",
                                owner_scope="harbor", actor="dev:local", reason="restore drill bootstrap",
                                client_request_id=f"boot-{uuid.uuid4()}")
    assert status == 201, out
    bucket = f"harbor-drill-{uuid.uuid4().hex[:8]}"
    boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1").create_bucket(Bucket=bucket)
    yield Settings(database_url=url, s3_bucket=bucket, s3_region="us-east-1", s3_endpoint_url=S3_ENDPOINT,
                   auth_mode="dev-local")
    for name in _CREATED[start:]:
        _drop(name)
    del _CREATED[start:]


@pytest.fixture
def store(settings):
    return ObjectStore(settings)


@pytest.fixture
def client(approver_settings, store):
    return TestClient(create_app(approver_settings, store), headers=SAME_ORIGIN)


# --- the procedure (ADR 0035 section 2) -------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Backup:
    archive: bytes
    taken_at: object
    label: str


def backup(settings) -> Backup:
    """pg_dump -Fc of the live database. The time is read from the same clock just before the dump starts."""
    with connect(settings.database_url) as conn:
        taken_at = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    name = settings.database_url.rsplit("/", 1)[1]
    return Backup(_in_postgres("pg_dump", "-U", "harbor", "-Fc", name), taken_at, f"drill-{uuid.uuid4().hex[:12]}")


def restore_into_new(settings, b: Backup) -> Settings:
    """pg_restore into a new database and migrate it. The live database is kept: it is the abandoned one, the only
    copy of what happened in the window."""
    url = _create(f"harbor_restored_{uuid.uuid4().hex[:8]}")
    _in_postgres("pg_restore", "-U", "harbor", "--exit-on-error", "-d", url.rsplit("/", 1)[1], stdin=b.archive)
    migrate(url)
    return dataclasses.replace(settings, database_url=url)


def record(restored, b: Backup, reason="drill: restore after losing the primary") -> dict:
    status, out = restore.record(restored.database_url, restore.Request(b.label, b.taken_at, "pg_restore",
                                                                         "admin:drill", reason))
    assert status == 201, out
    return out


def new_case(client, settings, store) -> str:
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    return case_id


def submit(settings, adapter, env=submit_worker.DEFAULT_ENV):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        return submit_worker.work_one(conn, adapter, env=env)


def make_due(settings) -> None:
    """Test-only: a scheduled retry is due now instead of after its backoff."""
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET not_before = now() WHERE kind = 'submit' AND state = 'retry_scheduled'")


def drain(settings, adapter, env=submit_worker.DEFAULT_ENV, limit=20) -> list:
    results = []
    for _ in range(limit):
        make_due(settings)
        r = submit(settings, adapter, env)
        if r is None:
            return results
        results.append(r)
    raise AssertionError(f"still claimable after {limit} claims: {results}")


def rows(settings, sql, *args) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchall()


def creates(sandbox, intent) -> int:
    """Create requests the destination received for this reference (simulator ground truth; lookups are not here)."""
    return len(destination(sandbox, intent["external_ref"])["received"])


def pending_and_unknown(client, settings, store, sandbox, erp, http) -> tuple[dict, dict]:
    """B: approved and sent once against a 5xx that created nothing (outcome unknown, retry scheduled). A: approved
    after it, its job queued (pending). Approved in that order so the one claim goes to B."""
    b_case = new_case(client, settings, store)   # one case at a time: validation claims the oldest queued job
    b = approve(client, settings, b_case, erp)
    fault(http, b, "transient_5xx", status=503)
    assert submit(settings, erp).action == "retry_scheduled"
    a_case = new_case(client, settings, store)
    a = approve(client, settings, a_case, erp)
    assert intent_of(settings, a_case)["status"] == "pending"
    assert intent_of(settings, b_case)["status"] == "outcome_unknown"
    assert destination(sandbox, a["external_ref"])["orders"] == []
    assert destination(sandbox, b["external_ref"])["orders"] == []
    return a, b


# --- AT-34 ------------------------------------------------------------------------------------------------------------

def test_at34_a_restore_reconciles_a_pending_and_an_unknown_intent_without_a_second_order(
        client, settings, store, sandbox, erp, http):
    a, b = pending_and_unknown(client, settings, store, sandbox, erp, http)

    snapshot = backup(settings)

    # The world moves on: A is sent and created; B's retry looks up (nothing yet), resends the same key and creates.
    drain(settings, erp)
    assert intent_of(settings, a["case_id"])["status"] == "confirmed"
    assert intent_of(settings, b["case_id"])["status"] == "confirmed"
    exactly_one_order(sandbox, a, posts=1)
    exactly_one_order(sandbox, b, posts=2)
    live_tokens = {r["intent_id"]: r["fencing_token"] for r in rows(
        settings, "SELECT intent_id, fencing_token FROM jobs WHERE kind = 'submit'")}

    # Isolation is at the process level: this test runs no worker from here, and nothing else connects to the
    # restored database (record() refuses otherwise).
    restored = restore_into_new(settings, snapshot)
    rec = record(restored, snapshot)

    # What the restore lost. The restored statuses are what Harbor knew at the backup, never proof of no create.
    assert {(s["intent_id"], s["intent_status"]) for s in rec["suspects"]} == {
        (str(a["id"]), "pending"), (str(b["id"]), "outcome_unknown")}
    assert rec["window"]["backup_taken_at"] == snapshot.taken_at.isoformat()
    attempts = "SELECT count(*) AS n FROM submission_attempts WHERE intent_id = %s"
    assert rows(restored, attempts, a["id"])[0]["n"] == 0 and rows(settings, attempts, a["id"])[0]["n"] == 1
    assert rows(restored, attempts, b["id"])[0]["n"] == 1 and rows(settings, attempts, b["id"])[0]["n"] == 2
    assert intent_of(restored, a["case_id"])["status"] == "pending"
    assert intent_of(restored, b["case_id"])["status"] == "outcome_unknown"
    for r in rows(restored, "SELECT intent_id, fencing_token FROM jobs WHERE kind = 'submit'"):
        assert r["fencing_token"] > live_tokens[r["intent_id"]]   # no token issued in the window is issued again

    # Reconcile: the normal worker, on the restored database.
    results = drain(restored, erp)
    assert [r.action for r in results] == ["submitted", "submitted"]

    # Destination truth: one order each, and not one create request since the backup world settled.
    exactly_one_order(sandbox, a, posts=1)
    exactly_one_order(sandbox, b, posts=2)
    floor = rec_floor(restored, rec["restore_id"], "submission_lookups_id_seq")
    for intent in (a, b):
        i = intent_of(restored, intent["case_id"])
        assert i["status"] == "confirmed" and i["confirmed_lookup_id"] > floor   # decided by a post-restore lookup
    assert rows(restored, "SELECT status FROM cases WHERE id = %s", a["case_id"])[0]["status"] == "submitted"

    # The restore's status: what destination truth supplied.
    report = {s["intent_id"]: s for s in restore.status(restored.database_url, rec["restore_id"])["suspects"]}
    for intent, was in ((a, "pending"), (b, "outcome_unknown")):
        s = report[str(intent["id"])]
        assert (s["intent_status"], s["intent_status_now"], s["decided"]) == (was, "confirmed", True)
        assert s["proof_since_restore"]["kind"] == "lookup"
        assert s["posts_since_restore"] == 0 and s["lookups_since_restore"] == {"FOUND": 1}

    with connect(restored.database_url) as conn:
        timeline = collect(conn, a["case_id"], "harbor")
    [entry] = [e for e in timeline if e["kind"] == "restore.recorded"]
    assert entry["detail"]["intent_status"] == "pending" and entry["refs"]["restore_id"] == rec["restore_id"]


def rec_floor(settings, restore_id, sequence) -> int:
    return int(rows(settings, "SELECT id_floors ->> %s AS f FROM harbor_restores WHERE id = %s",
                    sequence, restore_id)[0]["f"])


# --- the other paths ADR 0035 names -----------------------------------------------------------------------------------

def test_a_pending_suspect_that_was_never_sent_is_looked_up_then_sent_once_under_its_own_key(
        client, settings, store, sandbox, erp, http):
    a, _ = pending_and_unknown(client, settings, store, sandbox, erp, http)
    snapshot = backup(settings)            # nothing moves on: A was never sent
    restored = restore_into_new(settings, snapshot)
    record(restored, snapshot)
    drain(restored, erp)
    i = intent_of(restored, a["case_id"])
    assert i["status"] == "confirmed" and i["confirmed_attempt_id"] is not None
    looked = rows(restored, "SELECT o.classification FROM submission_lookups l JOIN submission_lookup_outcomes o "
                            "ON o.lookup_id = l.id WHERE l.intent_id = %s ORDER BY l.id", a["id"])
    assert [r["classification"] for r in looked] == ["NOT_VISIBLE"]   # asked first; not found proves nothing
    exactly_one_order(sandbox, a, posts=1)                               # then the same key, once


def test_a_suspect_past_its_budget_window_holds_without_a_request_and_its_resume_looks_up_first(
        client, settings, store, sandbox, erp, http):
    _, b = pending_and_unknown(client, settings, store, sandbox, erp, http)
    snapshot = backup(settings)
    drain(settings, erp)                   # B is created in the window
    restored = restore_into_new(settings, snapshot)
    rec = record(restored, snapshot)
    late = submit_worker.Env(clock=lambda: submit_worker.utc_now() + timedelta(minutes=31))
    make_due(restored)
    result = submit(restored, erp, late)
    assert (result.action, result.detail["reason"]) == ("exhausted", "SUBMISSION_BUDGET_EXHAUSTED")
    assert rows(restored, "SELECT count(*) AS n FROM submission_lookups WHERE intent_id = %s AND id > %s",
                b["id"], rec_floor(restored, rec["restore_id"], "submission_lookups_id_seq"))[0]["n"] == 0
    exactly_one_order(sandbox, b, posts=2)  # no request from the restored database

    admin = TestClient(create_app(dataclasses.replace(restored, dev_roles=("administrator",)),
                                  ObjectStore(restored)), headers=SAME_ORIGIN)
    assert resume(admin, b).status_code == 201
    assert rows(restored, "SELECT status FROM cases WHERE id = %s", b["case_id"])[0]["status"] == "outcome_unknown"
    drain(restored, erp)
    assert intent_of(restored, b["case_id"])["confirmed_lookup_id"] is not None
    exactly_one_order(sandbox, b, posts=2)


def test_while_paused_a_pending_suspect_is_looked_up_and_confirmed_never_parked(
        client, settings, store, sandbox, erp, http):
    a, b = pending_and_unknown(client, settings, store, sandbox, erp, http)
    snapshot = backup(settings)
    drain(settings, erp)
    restored = restore_into_new(settings, snapshot)
    rec = record(restored, snapshot)
    admin = TestClient(create_app(dataclasses.replace(restored, dev_roles=("administrator",)),
                                  ObjectStore(restored)), headers=SAME_ORIGIN)
    assert pause(admin).status_code == 201
    drain(restored, erp)
    for intent in (a, b):
        assert intent_of(restored, intent["case_id"])["status"] == "confirmed"
    assert rows(restored, "SELECT count(*) AS n FROM dispatch_pause_holds")[0]["n"] == 0
    exactly_one_order(sandbox, a, posts=1)
    exactly_one_order(sandbox, b, posts=2)
    assert all(s["decided"] for s in restore.status(restored.database_url, rec["restore_id"])["suspects"])


# --- the record -------------------------------------------------------------------------------------------------------

def test_the_record_refuses_another_connection_a_newer_schema_and_a_reused_label(client, settings, store):
    snapshot = backup(settings)
    restored = restore_into_new(settings, snapshot)
    req = restore.Request(snapshot.label, snapshot.taken_at, "pg_restore", "admin:drill", "drill")

    with psycopg.connect(restored.database_url):   # a Harbor process still running
        with pytest.raises(restore.RestoreRefused) as exc:
            restore.record(restored.database_url, req)
    assert exc.value.code == "RESTORE_NOT_ISOLATED"

    with psycopg.connect(restored.database_url) as conn:
        conn.execute("INSERT INTO schema_migrations (name) VALUES ('9999_from_newer_code.sql')")
    with pytest.raises(restore.RestoreRefused) as exc:
        restore.record(restored.database_url, req)
    assert exc.value.code == "RESTORE_SCHEMA_AHEAD"
    with psycopg.connect(restored.database_url) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE name = '9999_from_newer_code.sql'")

    first = restore.record(restored.database_url, req)
    assert first[0] == 201
    again = restore.record(restored.database_url, req)
    assert again == (200, first[1])
    with pytest.raises(restore.RestoreRefused) as exc:
        restore.record(restored.database_url, dataclasses.replace(req, reason="another reason"))
    assert exc.value.code == "LABEL_REUSED"
    assert rows(restored, "SELECT count(*) AS n FROM harbor_restores")[0]["n"] == 1


def test_the_record_ends_sessions_moves_every_counter_and_is_append_only(client, settings, store):
    with connect(settings.database_url) as conn:
        conn.execute("INSERT INTO sessions (token_sha256, issuer, subject, roles, scope, expires_at) "
                     "VALUES (%s, 'dev', 'someone', '{reviewer}', 'harbor', now() + interval '1 hour')",
                     ("a" * 64,))
    snapshot = backup(settings)
    restored = restore_into_new(settings, snapshot)
    before = {r["sequencename"]: r["last_value"] for r in rows(
        restored, "SELECT sequencename, last_value FROM pg_sequences WHERE schemaname = current_schema()")}
    rec = record(restored, snapshot)
    assert rec["sessions_ended"] == 1
    assert rows(restored, "SELECT count(*) AS n FROM sessions WHERE ended_at IS NULL")[0]["n"] == 0
    for name, value in before.items():
        assert rec_floor(restored, rec["restore_id"], name) >= (value or 0) + restore.ID_GAP
    for sql in ("UPDATE harbor_restores SET reason = 'edited'", "DELETE FROM harbor_restores",
                "TRUNCATE harbor_restore_suspects", "TRUNCATE harbor_restores CASCADE"):
        with psycopg.connect(restored.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)


def test_the_database_refuses_the_new_edges_without_a_post_restore_lookup_of_a_suspect(
        client, settings, store, sandbox, erp, http):
    a, _ = pending_and_unknown(client, settings, store, sandbox, erp, http)
    # Not a suspect: no restore lists it.
    for status in ("confirmed", "outcome_unknown"):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE submission_intents SET status = %s WHERE id = %s", (status, a["id"]))
    # A suspect, but no lookup since its restore.
    snapshot = backup(settings)
    restored = restore_into_new(settings, snapshot)
    record(restored, snapshot)
    with psycopg.connect(restored.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE submission_intents SET status = 'outcome_unknown' WHERE id = %s", (a["id"],))
