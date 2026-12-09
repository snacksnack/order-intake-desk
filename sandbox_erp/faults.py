"""Fault injection (PRD 12.2). Admin-only, and absent unless SANDBOX_FAULTS_ENABLED=1.

A fault is armed for the next request (or the next request for one external reference) and consumed when it
fires. Every firing is logged with its ground truth, e.g. "the order was created and the response dropped".
The order API never reads or returns that log: only the admin API does.
"""

import psycopg
from psycopg.types.json import Jsonb

BEFORE = ("temporary_429", "transient_5xx", "reject_before_create", "change_stock", "change_price")
AT_COMMIT = ("delay_before_commit", "drop_response_after_commit", "mismatched_receipt", "delay_lookup_visibility")
SPECIAL = ("replay_concurrently",)
KINDS = BEFORE + AT_COMMIT + SPECIAL


def arm(conn: psycopg.Connection, kind: str, match_ref: str | None, params: dict, times: int) -> int:
    if kind not in KINDS:
        raise ValueError(f"unknown fault kind {kind!r}; one of {', '.join(KINDS)}")
    return conn.execute("INSERT INTO faults (kind, match_ref, params, remaining) VALUES (%s, %s, %s, %s) "
                        "RETURNING id", (kind, match_ref, Jsonb(params), times)).fetchone()["id"]


def _take(conn: psycopg.Connection, kinds: tuple[str, ...], external_ref: str) -> dict | None:
    return conn.execute(
        "UPDATE faults SET remaining = remaining - 1 WHERE id = ("
        "  SELECT id FROM faults WHERE remaining > 0 AND kind = ANY(%s) AND (match_ref IS NULL OR match_ref = %s)"
        "  ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id, kind, params",
        (list(kinds), external_ref)).fetchone()


def take_before(conn, external_ref: str) -> dict | None:
    return _take(conn, BEFORE, external_ref)


def take_commit(conn, external_ref: str) -> dict | None:
    return _take(conn, AT_COMMIT, external_ref)


def take_special(conn, external_ref: str) -> dict | None:
    return _take(conn, SPECIAL, external_ref)


def log(conn: psycopg.Connection, fault: dict, external_ref: str | None, ground_truth: dict) -> None:
    conn.execute("INSERT INTO fault_events (fault_id, kind, external_ref, ground_truth) VALUES (%s, %s, %s, %s)",
                 (fault["id"], fault["kind"], external_ref, Jsonb(ground_truth)))


def events(conn: psycopg.Connection) -> list[dict]:
    return [{**r, "at": r["at"].isoformat()} for r in
            conn.execute("SELECT id, fault_id, kind, external_ref, ground_truth, at FROM fault_events ORDER BY id")]
