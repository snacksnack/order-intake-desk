"""Sandbox database access and its own migration runner (its schema is not the application's)."""

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = Path(__file__).resolve().parent / "migrations"


def connect(database_url: str, **kwargs) -> psycopg.Connection:
    return psycopg.connect(database_url, row_factory=dict_row, **kwargs)


def migrate(database_url: str) -> list[str]:
    applied = []
    with connect(database_url) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        conn.execute("SELECT pg_advisory_xact_lock(7480001)")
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
