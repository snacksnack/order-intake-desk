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
    """Apply pending migrations in name order, each in its own transaction. Returns the names applied."""
    applied = []
    with connect(database_url) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        conn.execute("SELECT pg_advisory_xact_lock(7410001)")  # one migrator at a time
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        conn.commit()
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text())
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied
