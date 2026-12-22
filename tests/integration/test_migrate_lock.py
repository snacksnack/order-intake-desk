"""Both migration runners serialize on a session advisory lock held for the whole run, recover from a failed
migration, and can be retried (RC1-816 for Harbor, RC1-862 for the sandbox and this shared battery).

The scenario the old xact lock missed: migrator A is mid-migration (its lock already released at the
snapshot commit) while migrator B snapshots the same applied set and applies the same files. The barrier
fixture migration blocks on a test-held lock, so a test parks A inside a migration, proves B commits to
its course (blocked on the migrator lock, or on the barrier under the old code), and only then lets them
run. Serialized, B re-reads the applied set and applies only what is still pending.
"""

import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from harbor import db as harbor_db
from sandbox_erp import db as sandbox_db
from tests.integration.conftest import ADMIN_URL, SANDBOX_ADMIN_URL, _require_services

BARRIER = 7416001  # test-only: the barrier fixture migration blocks on it
DEADLINE = 30.0

RUNNERS = {
    "harbor": (harbor_db, ADMIN_URL, 7410001),
    "sandbox": (sandbox_db, SANDBOX_ADMIN_URL, 7480001),
}


def plain_migration(marker: str) -> str:
    return f"CREATE TABLE marker_{marker} (applied_by text NOT NULL);\n" \
           f"INSERT INTO marker_{marker} (applied_by) VALUES ('{marker}');\n"


def barrier_migration(marker: str) -> str:
    return f"SELECT pg_advisory_xact_lock({BARRIER});\n" + plain_migration(marker)


@dataclass
class Runner:
    module: object
    url: str
    lock: int
    dir: Path
    results: dict[str, list[str]] = field(default_factory=dict)
    errors: dict[str, Exception] = field(default_factory=dict)

    def migrate_thread(self, label: str) -> threading.Thread:
        def run() -> None:
            try:
                self.results[label] = self.module.migrate(self.url)
            except Exception as exc:  # noqa: BLE001 - the assertions report it
                self.errors[label] = exc
        t = threading.Thread(target=run)
        t.start()
        return t


@pytest.fixture(params=sorted(RUNNERS))
def runner(request, tmp_path, monkeypatch):
    module, admin_url, lock_id = RUNNERS[request.param]
    _require_services()
    name = f"migr_{request.param[:4]}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    monkeypatch.setattr(module, "MIGRATIONS", Path(tmp_path))
    yield Runner(module, admin_url.rsplit("/", 1)[0] + f"/{name}", lock_id, tmp_path)
    with psycopg.connect(admin_url, autocommit=True) as conn:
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


def _applied(conn) -> list[str]:
    return [r["name"] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY name")]


def _race(runner: Runner, pending: str) -> psycopg.Connection:
    """Park migrator A inside `pending` on the barrier, prove B is blocked, release, join both."""
    with psycopg.connect(runner.url, row_factory=dict_row) as watch:
        watch.autocommit = True
        watch.execute(f"SELECT pg_advisory_lock({BARRIER})")
        try:
            a = runner.migrate_thread("a")
            _wait_for(lambda: _advisory_waiters(watch, [BARRIER]) == 1, "migrator A inside the migration")
            b = runner.migrate_thread("b")
            # Serialized, B waits on the migrator lock before its snapshot; the old code sailed past it
            # and blocked on the barrier inside its own copy of the migration.
            _wait_for(lambda: _advisory_waiters(watch, [BARRIER, runner.lock]) == 2, "migrator B blocked")
        finally:
            watch.execute(f"SELECT pg_advisory_unlock({BARRIER})")
        a.join(timeout=DEADLINE)
        b.join(timeout=DEADLINE)
        assert not a.is_alive() and not b.is_alive(), "a migrator never finished"
        assert runner.errors == {}, f"a migrator raised: {runner.errors}"
        assert sorted(runner.results.values()) == [[], [pending]], runner.results


def test_concurrent_migrators_serialize(runner):
    (runner.dir / "0001_one.sql").write_text(barrier_migration("one"))
    _race(runner, "0001_one.sql")
    with psycopg.connect(runner.url, row_factory=dict_row) as conn:
        assert _applied(conn) == ["0001_one.sql"]
        assert conn.execute("SELECT count(*) AS n FROM marker_one").fetchone()["n"] == 1


def test_concurrent_migrators_on_partially_migrated_database(runner):
    (runner.dir / "0001_one.sql").write_text(plain_migration("one"))
    assert runner.module.migrate(runner.url) == ["0001_one.sql"]
    (runner.dir / "0002_two.sql").write_text(barrier_migration("two"))
    _race(runner, "0002_two.sql")
    with psycopg.connect(runner.url, row_factory=dict_row) as conn:
        assert _applied(conn) == ["0001_one.sql", "0002_two.sql"]
        for marker in ("one", "two"):
            assert conn.execute(f"SELECT count(*) AS n FROM marker_{marker}").fetchone()["n"] == 1


def test_failed_migration_stays_unapplied_and_the_run_retries(runner):
    (runner.dir / "0001_one.sql").write_text(plain_migration("one"))
    (runner.dir / "0002_two.sql").write_text(plain_migration("two") + "SELECT 1/0;\n")
    with pytest.raises(psycopg.errors.DivisionByZero):
        runner.module.migrate(runner.url)
    with psycopg.connect(runner.url, row_factory=dict_row) as conn:
        assert _applied(conn) == ["0001_one.sql"], "the failed migration must not be recorded"
        tables = {r["t"] for r in conn.execute(
            "SELECT tablename AS t FROM pg_tables WHERE schemaname = 'public'")}
        assert "marker_two" not in tables, "the failed migration's work must be rolled back"
    # The failed run released its lock, so a corrected retry proceeds and applies only what is pending.
    (runner.dir / "0002_two.sql").write_text(plain_migration("two"))
    assert runner.module.migrate(runner.url) == ["0002_two.sql"]
    with psycopg.connect(runner.url, row_factory=dict_row) as conn:
        assert _applied(conn) == ["0001_one.sql", "0002_two.sql"]
