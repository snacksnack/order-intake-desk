"""Two concurrent migrators serialize on a session advisory lock held for the whole run (RC1-816).

The scenario the old xact lock missed: migrator A is mid-migration (its lock already released at the
snapshot commit) while migrator B snapshots the same empty applied set and applies the same files.
The fixture migration blocks on a test-held barrier lock, so the test parks A inside a migration,
proves B commits to its course (blocked on the migrator lock, or on the barrier under the old code),
and only then lets them run. Serialized, B re-reads the applied set and applies nothing.
"""

import threading
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from harbor import db as harbor_db
from tests.integration.conftest import ADMIN_URL, _require_services

MIGRATOR_LOCK = 7410001  # harbor.db.migrate's lock
BARRIER = 7416001        # test-only: the fixture migration blocks on it
DEADLINE = 30.0

MIGRATION_SQL = f"""\
SELECT pg_advisory_xact_lock({BARRIER});
CREATE TABLE migration_marker (applied_by text NOT NULL);
INSERT INTO migration_marker (applied_by) VALUES ('0001');
"""


@pytest.fixture()
def fresh_db():
    _require_services()
    name = f"harbor_migr_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    yield ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _advisory_waiters(conn, lock_ids) -> int:
    """Ungranted advisory-lock waits on this database for the given ids (advisory locks are per-database)."""
    row = conn.execute(
        "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        "AND objid = ANY(%s)", (list(lock_ids),)).fetchone()
    return row["n"]


def _wait_for(predicate, what: str) -> None:
    deadline = time.monotonic() + DEADLINE
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(f"timed out waiting for {what}")


def test_concurrent_migrators_serialize(fresh_db, tmp_path, monkeypatch):
    (tmp_path / "0001_marker.sql").write_text(MIGRATION_SQL)
    monkeypatch.setattr(harbor_db, "MIGRATIONS", Path(tmp_path))

    results: dict[str, list[str]] = {}
    errors: dict[str, Exception] = {}

    def run(label: str) -> None:
        try:
            results[label] = harbor_db.migrate(fresh_db)
        except Exception as exc:  # noqa: BLE001 - the assertion below reports it
            errors[label] = exc

    with psycopg.connect(fresh_db, row_factory=psycopg.rows.dict_row) as watch:
        watch.autocommit = True
        watch.execute(f"SELECT pg_advisory_lock({BARRIER})")  # park the fixture migration mid-run
        try:
            a = threading.Thread(target=run, args=("a",))
            a.start()
            _wait_for(lambda: _advisory_waiters(watch, [BARRIER]) == 1, "migrator A inside the migration")

            b = threading.Thread(target=run, args=("b",))
            b.start()
            # Serialized, B waits on the migrator lock before its snapshot; the old code sailed past it
            # and blocked on the barrier inside its own copy of the migration.
            _wait_for(lambda: _advisory_waiters(watch, [BARRIER, MIGRATOR_LOCK]) == 2, "migrator B blocked")
        finally:
            watch.execute(f"SELECT pg_advisory_unlock({BARRIER})")
        a.join(timeout=DEADLINE)
        b.join(timeout=DEADLINE)
        assert not a.is_alive() and not b.is_alive(), "a migrator never finished"

        assert errors == {}, f"a migrator raised: {errors}"
        assert sorted(results.values()) == [[], ["0001_marker.sql"]], results
        names = [r["name"] for r in watch.execute("SELECT name FROM schema_migrations")]
        assert names == ["0001_marker.sql"]
        marker = watch.execute("SELECT count(*) AS n FROM migration_marker").fetchone()
        assert marker["n"] == 1
