"""Postgres access (psycopg 3) and the migration runner."""

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from harbor import diagnostics

# Every process that touches case data imports this module: diagnostics are value-free from here on (ADR 0032).
diagnostics.install()

MIGRATIONS = Path(__file__).resolve().parent.parent.parent / "migrations"


def connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, row_factory=dict_row)


def migrate(database_url: str) -> list[str]:
    """Apply pending migrations in name order, each in its own transaction. Returns the names applied.

    One migrator at a time (RC1-816): a session advisory lock is held across the whole run, so a second
    migrator waits, then re-reads the applied set and applies only what is still pending. The URL must be
    a direct, session-preserving connection: a transaction pooler silently breaks session advisory locks.
    """
    applied = []
    with connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_lock(7410001)")
        conn.commit()  # the session lock survives the commit; released in the finally and on disconnect
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                         "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
            done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
            conn.commit()
            for path in sorted(MIGRATIONS.glob("*.sql")):
                if path.name in done:
                    continue
                with conn.transaction():
                    conn.execute(path.read_text())
                    conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
                applied.append(path.name)
        finally:
            conn.rollback()  # a failed migration leaves an aborted transaction; clear it so the unlock runs
            conn.execute("SELECT pg_advisory_unlock(7410001)")
            conn.commit()
    return applied
