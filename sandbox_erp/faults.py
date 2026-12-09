"""Fault injection (PRD 12.2). Admin-only, and absent unless SANDBOX_FAULTS_ENABLED=1.

A fault is armed for the next request (or the next request for one external reference) and consumed when it
fires. Every firing is logged with its ground truth, e.g. "the order was created and the response dropped".
The order API never reads or returns that log: only the admin API does.

A fact change (`set_price`, `set_stock`) is not armed: it applies at once, so a test or a demo can change a price
or a stock level between two validations (RC1-759, AT-25). It is recorded as a fault that has already fired, with
its before and after values as ground truth. It does not bump the dataset's price or catalog version: a changed
price is a current fact, not a different price list.
"""

from decimal import Decimal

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


def change_fact(conn: psycopg.Connection, dataset: str, *, sku: str, customer_id: str | None = None,
                unit_price: Decimal | None = None, on_hand: int | None = None) -> dict:
    """Apply a price or stock change now, in one transaction with its log entry. Returns the ground truth."""
    with conn.transaction():
        if unit_price is not None:
            kind = "set_price"
            row = conn.execute("UPDATE prices p SET unit_price = %s, updated_at = now() FROM prices old "
                               "WHERE p.dataset = %s AND p.customer_id = %s AND p.sku = %s AND old.dataset = p.dataset "
                               "AND old.customer_id = p.customer_id AND old.sku = p.sku "
                               "RETURNING old.unit_price::text AS before, p.unit_price::text AS after",
                               (unit_price, dataset, customer_id, sku)).fetchone()
        else:
            kind = "set_stock"
            row = conn.execute("UPDATE stock s SET on_hand = greatest(%s, s.reserved), updated_at = now() "
                               "FROM stock old WHERE s.dataset = %s AND s.sku = %s AND old.dataset = s.dataset "
                               "AND old.sku = s.sku RETURNING old.on_hand AS before, s.on_hand AS after, "
                               "s.on_hand - s.reserved AS available", (on_hand, dataset, sku)).fetchone()
        if row is None:
            raise LookupError("no such price or stock row in the current dataset")
        params = {"sku": sku, "customer_id": customer_id, "unit_price": None if unit_price is None else str(unit_price),
                  "on_hand": on_hand}
        fault = conn.execute("INSERT INTO faults (kind, params, remaining) VALUES (%s, %s, 0) RETURNING id, kind",
                             (kind, Jsonb(params))).fetchone()
        truth = {"dataset": dataset, **params, **{k: row[k] for k in row}}
        log(conn, fault, None, truth)
    return truth
