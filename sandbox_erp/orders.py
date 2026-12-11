"""Create and look up orders (PRD SU-03 to SU-05).

create_order runs one transaction: claim the idempotency key and external reference (advisory locks, backed by
unique constraints), check customer, ship-to, lines and prices against current facts, lock and check stock, then
write the order, its lines, the reservations and the idempotency receipt. Any business rejection is stored as the
key's result with no order and no reservation. Nothing partial is ever visible.
"""

import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import psycopg
from psycopg.types.json import Jsonb

from sandbox_erp import faults
from sandbox_erp.contract import OrderPayload, payload_sha256
from sandbox_erp.db import connect
from sandbox_erp.seed import current_dataset

CENT = Fraction(1, 100)


@dataclass
class Result:
    status: int
    body: dict
    headers: dict | None = None
    hold_seconds: float = 0       # drop-response fault: keep the connection open this long, then fail


# --- arithmetic (independent of the application's harbor.money on purpose) ------------------------------------------

def _cents(x: Fraction) -> Decimal:
    scaled = abs(x) * 100
    cents = int(scaled) + (1 if scaled - int(scaled) >= Fraction(1, 2) else 0)
    return (Decimal(cents if x >= 0 else -cents) / 100).quantize(Decimal("0.01"))


def _price_text(p: Decimal) -> str:
    whole, frac = f"{p.quantize(Decimal('0.0001'))}".split(".")
    return f"{whole}.{frac.rstrip('0').ljust(2, '0')}"


# --- receipts --------------------------------------------------------------------------------------------------------

def _receipt(conn: psycopg.Connection, order_id: str) -> dict:
    o = conn.execute("SELECT * FROM orders WHERE id = %s", (order_id,)).fetchone()
    lines = conn.execute("SELECT * FROM order_lines WHERE order_id = %s ORDER BY line_no", (order_id,)).fetchall()
    return {
        "order_id": o["id"], "dataset": o["dataset"], "external_ref": o["external_ref"],
        "customer_id": o["customer_id"], "payload_sha256": o["payload_sha256"].strip(), "accepted": o["payload"],
        "committed_at": o["committed_at"].isoformat(), "currency": o["payload"]["currency"],
        "subtotal": f"{o['subtotal']}",
        "lines": [{"line_no": ln["line_no"], "line_ref": ln["line_ref"], "sku": ln["sku"], "unit": ln["unit"],
                   "quantity": o["payload"]["lines"][ln["line_no"] - 1]["quantity"],
                   "base_quantity": ln["base_quantity"], "price_unit": ln["price_unit"],
                   "unit_price": _price_text(ln["unit_price"]),
                   "amount": f"{ln['amount']}"} for ln in lines],
    }


def _rejection(payload: OrderPayload, reasons: list[dict]) -> dict:
    return {"rejected": True, "no_order_created": True, "no_stock_reserved": True,
            "external_ref": payload.external_ref, "reasons": reasons}


def _error(status: int, code: str, message: str, **extra) -> Result:
    return Result(status, {"error": {"code": code, "message": message, **extra}})


# --- checks against current facts ------------------------------------------------------------------------------------

def _check_terms(conn: psycopg.Connection, p: OrderPayload) -> list[dict]:
    reasons: list[dict] = []

    def reason(code, field, expected=None, received=None, line_ref=None):
        reasons.append({"code": code, "field": field, "line_ref": line_ref, "expected": expected,
                        "received": received})

    d = p.dataset
    if p.currency != "USD":
        reason("CURRENCY_UNSUPPORTED", "currency", "USD", p.currency)
    if conn.execute("SELECT 1 FROM customers WHERE dataset = %s AND id = %s", (d, p.customer_id)).fetchone() is None:
        reason("UNKNOWN_CUSTOMER", "customer_id", None, p.customer_id)
        return reasons
    if conn.execute("SELECT 1 FROM addresses WHERE dataset = %s AND id = %s AND customer_id = %s",
                    (d, p.ship_to.address_id, p.customer_id)).fetchone() is None:
        reason("UNKNOWN_SHIP_TO", "ship_to.address_id", None, p.ship_to.address_id)

    total = Decimal("0.00")
    for line in p.lines:
        total += Decimal(line.amount)
        f = f"lines[{line.line_ref}]"
        prod = conn.execute("SELECT * FROM products WHERE dataset = %s AND sku = %s", (d, line.sku)).fetchone()
        if prod is None:
            reason("UNKNOWN_SKU", f"{f}.sku", None, line.sku, line.line_ref)
            continue
        if prod["status"] != "active":
            reason("DISCONTINUED_SKU", f"{f}.sku", None, line.sku, line.line_ref)
        pack = next((k for k in prod["packaging"] if k["unit"] == line.unit), None)
        if pack is None:
            reason("UNIT_NOT_SOLD", f"{f}.unit", [k["unit"] for k in prod["packaging"]], line.unit, line.line_ref)
            continue
        qty = Fraction(line.quantity)
        if qty.denominator != 1 and not pack["allow_fractional"]:
            reason("FRACTIONAL_PACK", f"{f}.quantity", None, line.quantity, line.line_ref)
        base = qty * pack["base_units"]
        if base != line.base_quantity:
            reason("BASE_QUANTITY_MISMATCH", f"{f}.base_quantity", str(base), line.base_quantity, line.line_ref)
        if line.price_unit != prod["price_unit"]:
            reason("PRICE_UNIT_MISMATCH", f"{f}.price_unit", prod["price_unit"], line.price_unit, line.line_ref)
            continue
        # FOR SHARE: a concurrent price change waits for this order, or this order sees the new price.
        price = conn.execute("SELECT unit_price FROM prices WHERE dataset = %s AND customer_id = %s AND sku = %s "
                             "FOR SHARE", (d, p.customer_id, line.sku)).fetchone()
        if price is None:
            reason("UNKNOWN_SKU", f"{f}.sku", "a priced SKU for this customer", line.sku, line.line_ref)
            continue
        if Decimal(line.unit_price) != price["unit_price"]:
            reason("PRICE_CHANGED", f"{f}.unit_price", _price_text(price["unit_price"]), line.unit_price,
                   line.line_ref)
        expected = _cents(Fraction(Decimal(line.unit_price)) * line.base_quantity / prod["price_unit_size"])
        if Decimal(line.amount) != expected:
            reason("AMOUNT_MISMATCH", f"{f}.amount", f"{expected}", line.amount, line.line_ref)
    if Decimal(p.subtotal) != total:
        reason("SUBTOTAL_MISMATCH", "subtotal", f"{total}", p.subtotal)
    return reasons


def _reserve(conn: psycopg.Connection, p: OrderPayload) -> tuple[list[dict], dict[str, int]]:
    """Lock stock rows in SKU order (no deadlocks) and check availability for the aggregated need (AT-13)."""
    need: dict[str, int] = {}
    for line in p.lines:
        need[line.sku] = need.get(line.sku, 0) + line.base_quantity
    reasons = []
    for sku in sorted(need):
        row = conn.execute("SELECT on_hand, reserved FROM stock WHERE dataset = %s AND sku = %s FOR UPDATE",
                           (p.dataset, sku)).fetchone()
        available = (row["on_hand"] - row["reserved"]) if row else 0
        if available < need[sku]:
            reasons.append({"code": "INSUFFICIENT_STOCK", "field": f"stock[{sku}]", "line_ref": None,
                            "expected": f"<= {available} available", "received": need[sku]})
    return reasons, need


# --- create -----------------------------------------------------------------------------------------------------------

def _store(conn, p: OrderPayload, key: str, sha: str, outcome: str, order_id, status: int, body: dict) -> None:
    conn.execute("INSERT INTO idempotency_records (dataset, key, request_sha256, external_ref, outcome, order_id, "
                 "status_code, response) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                 (p.dataset, key, sha, p.external_ref, outcome, order_id, status, Jsonb(body)))


def _replay(conn, p: OrderPayload, key: str, sha: str) -> Result | None:
    row = conn.execute("SELECT request_sha256, status_code, response FROM idempotency_records "
                       "WHERE dataset = %s AND key = %s", (p.dataset, key)).fetchone()
    if row is None:
        return None
    if row["request_sha256"].strip() != sha:
        return _error(409, "IDEMPOTENCY_CONFLICT", "This key was already used with a different payload. "
                      "Nothing was created.", no_order_created=True)
    return Result(200 if row["status_code"] == 201 else row["status_code"], {**row["response"], "replayed": True})


def create_order(database_url: str, p: OrderPayload, key: str, faults_on: bool) -> Result:
    sha = payload_sha256(p)
    with connect(database_url, autocommit=True) as conn:
        if p.dataset != current_dataset(conn):
            return _error(409, "DATASET_RETIRED", f"Dataset {p.dataset!r} is not the current dataset. "
                          "Nothing was created.", no_order_created=True)
        if (prior := _replay(conn, p, key, sha)) is not None:
            return prior

        before = faults.take_before(conn, p.external_ref) if faults_on else None
        if before is not None:
            early = _apply_before(conn, before, p, key, sha)
            if early is not None:
                return early
        commit_fault = faults.take_commit(conn, p.external_ref) if faults_on else None

        with conn.transaction():
            # Serialize requests for the same key and the same external reference; the unique constraints on
            # idempotency_records and orders stay the final guard.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (f"{p.dataset}|key|{key}",))
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 2))",
                         (f"{p.dataset}|ref|{p.external_ref}",))
            if (prior := _replay(conn, p, key, sha)) is not None:
                return prior
            # The dataset check that decides (RC1-774): inside this transaction, holding the dataset row FOR SHARE,
            # which a reset's retirement needs FOR UPDATE. The check above only saves work.
            live = conn.execute("SELECT retired_at FROM datasets WHERE id = %s FOR SHARE", (p.dataset,)).fetchone()
            if live is None or live["retired_at"] is not None:
                return _error(409, "DATASET_RETIRED", f"Dataset {p.dataset!r} is not the current dataset. "
                              "Nothing was created.", no_order_created=True)
            existing = conn.execute("SELECT id FROM orders WHERE dataset = %s AND external_ref = %s",
                                    (p.dataset, p.external_ref)).fetchone()
            if existing:
                return _error(409, "EXTERNAL_REFERENCE_EXISTS", "An order already exists for this external "
                              "reference under another key. Nothing was created.", no_order_created=True,
                              order_id=existing["id"])
            reasons = _check_terms(conn, p)
            if not reasons:
                stock_reasons, need = _reserve(conn, p)
                reasons += stock_reasons
            if reasons:
                body = _rejection(p, reasons)
                _store(conn, p, key, sha, "rejected", None, 422, body)
                return Result(422, body)

            order_id = "SO-" + str(conn.execute("SELECT nextval('order_numbers') AS n").fetchone()["n"])
            conn.execute("INSERT INTO orders (id, dataset, external_ref, customer_id, payload, payload_sha256, "
                         "subtotal) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                         (order_id, p.dataset, p.external_ref, p.customer_id, Jsonb(p.model_dump(mode="json")), sha,
                          Decimal(p.subtotal)))
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO order_lines (order_id, line_no, line_ref, sku, unit, quantity, "
                                "base_quantity, price_unit, unit_price, amount) "
                                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                                [(order_id, n, ln.line_ref, ln.sku, ln.unit, Decimal(ln.quantity), ln.base_quantity,
                                  ln.price_unit, Decimal(ln.unit_price), Decimal(ln.amount))
                                 for n, ln in enumerate(p.lines, 1)])
                cur.executemany("INSERT INTO reservations (order_id, dataset, sku, base_quantity) "
                                "VALUES (%s, %s, %s, %s)", [(order_id, p.dataset, s, q) for s, q in need.items()])
                cur.executemany("UPDATE stock SET reserved = reserved + %s, updated_at = now() "
                                "WHERE dataset = %s AND sku = %s", [(q, p.dataset, s) for s, q in need.items()])
            receipt = _receipt(conn, order_id)
            _store(conn, p, key, sha, "created", order_id, 201, receipt)
            if commit_fault is not None and commit_fault["kind"] == "delay_lookup_visibility":
                visible = datetime.now(UTC) + timedelta(seconds=float(commit_fault["params"].get("seconds", 30)))
                conn.execute("INSERT INTO lookup_delays (order_id, visible_after) VALUES (%s, %s)",
                             (order_id, visible))
            if commit_fault is not None and commit_fault["kind"] == "delay_before_commit":
                time.sleep(float(commit_fault["params"].get("seconds", 2)))

    if commit_fault is not None:
        return _apply_after_commit(database_url, commit_fault, p, order_id, receipt)
    return Result(201, receipt)


def _apply_before(conn, fault: dict, p: OrderPayload, key: str, sha: str) -> Result | None:
    kind, params = fault["kind"], fault["params"]
    if kind == "temporary_429":
        retry = int(params.get("retry_after", 5))
        faults.log(conn, fault, p.external_ref, {"order_created": False, "status": 429})
        return Result(429, {"error": {"code": "THROTTLED", "message": "Too many requests. Nothing was created.",
                                      "no_order_created": True}}, headers={"Retry-After": str(retry)})
    if kind == "transient_5xx":
        status = int(params.get("status", 503))
        faults.log(conn, fault, p.external_ref, {"order_created": False, "status": status})
        return _error(status, "UNAVAILABLE", "Temporarily unavailable.")
    if kind == "reject_before_create":
        body = _rejection(p, [{"code": "INJECTED_REJECTION", "field": None, "line_ref": None, "expected": None,
                               "received": None}])
        with conn.transaction():
            _store(conn, p, key, sha, "rejected", None, 422, body)
        faults.log(conn, fault, p.external_ref, {"order_created": False, "reservation": False})
        return Result(422, body)
    if kind == "change_stock":
        before = conn.execute("SELECT on_hand, reserved FROM stock WHERE dataset = %s AND sku = %s",
                              (p.dataset, params["sku"])).fetchone()
        on_hand = max(int(params["on_hand"]), before["reserved"])
        conn.execute("UPDATE stock SET on_hand = %s, updated_at = now() WHERE dataset = %s AND sku = %s",
                     (on_hand, p.dataset, params["sku"]))
        faults.log(conn, fault, p.external_ref, {"sku": params["sku"], "on_hand_before": before["on_hand"],
                                                 "on_hand_after": on_hand})
    elif kind == "change_price":
        before = conn.execute("SELECT unit_price FROM prices WHERE dataset = %s AND customer_id = %s AND sku = %s",
                              (p.dataset, p.customer_id, params["sku"])).fetchone()
        conn.execute("UPDATE prices SET unit_price = %s, updated_at = now() WHERE dataset = %s AND customer_id = %s "
                     "AND sku = %s", (Decimal(params["unit_price"]), p.dataset, p.customer_id, params["sku"]))
        faults.log(conn, fault, p.external_ref, {"sku": params["sku"], "price_before": str(before["unit_price"]),
                                                 "price_after": params["unit_price"]})
    return None


def _apply_after_commit(database_url: str, fault: dict, p: OrderPayload, order_id: str, receipt: dict) -> Result:
    kind, params = fault["kind"], fault["params"]
    with connect(database_url, autocommit=True) as conn:
        if kind == "drop_response_after_commit":
            hold = float(params.get("hold_seconds", 30))
            faults.log(conn, fault, p.external_ref, {"order_created": True, "order_id": order_id,
                                                     "response": "dropped", "hold_seconds": hold})
            return Result(502, {"error": {"code": "RESPONSE_DROPPED"}}, hold_seconds=hold)
        if kind == "mismatched_receipt":
            bad = _mutate(receipt, params.get("mutation", "subtotal"))
            faults.log(conn, fault, p.external_ref, {"order_created": True, "order_id": order_id,
                                                     "mutation": params.get("mutation", "subtotal")})
            return Result(201, bad)
        faults.log(conn, fault, p.external_ref, {"order_created": True, "order_id": order_id,
                                                 **({"visible_after_seconds": params.get("seconds", 30)}
                                                    if kind == "delay_lookup_visibility"
                                                    else {"delayed_seconds": params.get("seconds", 2)})})
    return Result(201, receipt)


def _mutate(receipt: dict, mutation: str) -> dict:
    bad = {**receipt, "lines": [dict(ln) for ln in receipt["lines"]]}
    if mutation == "subtotal":
        bad["subtotal"] = f"{Decimal(bad['subtotal']) + Decimal('1.00')}"
    elif mutation == "drop_line":
        bad["lines"] = bad["lines"][:-1]
    elif mutation == "quantity":
        bad["lines"][0]["base_quantity"] += 1
    elif mutation == "payload_sha256":
        bad["payload_sha256"] = "0" * 64
    return bad


# --- lookup -----------------------------------------------------------------------------------------------------------

def lookup_by_external_ref(database_url: str, dataset: str, external_ref: str) -> Result:
    with connect(database_url, autocommit=True) as conn:
        row = conn.execute("SELECT o.id, d.visible_after FROM orders o LEFT JOIN lookup_delays d ON d.order_id = o.id "
                           "WHERE o.dataset = %s AND o.external_ref = %s", (dataset, external_ref)).fetchone()
        if row is None or (row["visible_after"] and row["visible_after"] > datetime.now(UTC)):
            return _error(404, "NOT_FOUND", "No order is visible for this external reference. Absence here is "
                          "not proof that none was created; retry the same key or look up again.")
        return Result(200, _receipt(conn, row["id"]))


def lookup_by_key(database_url: str, dataset: str, key: str) -> Result:
    with connect(database_url, autocommit=True) as conn:
        row = conn.execute("SELECT status_code, response FROM idempotency_records WHERE dataset = %s AND key = %s",
                           (dataset, key)).fetchone()
    if row is None:
        return _error(404, "NOT_FOUND", "No result is recorded for this key.")
    return Result(200, {"status_code": row["status_code"], "result": row["response"]})
