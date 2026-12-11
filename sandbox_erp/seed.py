"""Seed a dataset from the versioned reference files, and reset by retiring the current one (PRD SU-09).

Two ways to reset:

- `seed_new_dataset`: retire whatever is current and seed a sandbox-named dataset. For a sandbox no order desk owns
  (first seed, local tinkering). An owned sandbox refuses it over HTTP (`OWNED_USE_CAS`).
- `seed_named` (RC1-774, ADR 0031 section 4.2): compare-and-set. Seed the dataset the owner named, retiring
  `expect_current` only if it is still current. A retired dataset is never current again: retirement is permanent
  (migration 0003) and only unknown ids are seeded.
"""

import argparse
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import yaml
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sandbox_erp.db import migrate

REFERENCE_ROOT = Path(__file__).resolve().parent.parent / "reference"


def _load(version: str) -> dict:
    folder = REFERENCE_ROOT / version
    return {name: yaml.safe_load((folder / f"{name}.yaml").read_text())
            for name in ("customers", "catalog", "prices", "inventory")}


def sandbox_id(conn: psycopg.Connection) -> str:
    """This sandbox's identity (ADR 0031 section 1): fixed when its database was created; a restore keeps it."""
    return str(conn.execute("SELECT sandbox_id FROM sandbox_identity").fetchone()["sandbox_id"])


def current_dataset(conn: psycopg.Connection) -> str | None:
    row = conn.execute("SELECT id FROM datasets WHERE retired_at IS NULL").fetchone()
    return row["id"] if row else None


def _insert_dataset(conn: psycopg.Connection, dataset: str, version: str) -> None:
    """Inside a transaction: the dataset row and its reference rows."""
    ref = _load(version)
    conn.execute("INSERT INTO datasets (id, reference_version, catalog_version, price_version) "
                 "VALUES (%s, %s, %s, %s)", (dataset, version, ref["catalog"]["catalog_version"],
                                             ref["prices"]["price_list_version"]))
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO customers (dataset, id, account_number, name) VALUES (%s, %s, %s, %s)",
                        [(dataset, c["id"], c["account_number"], c["name"]) for c in ref["customers"]["customers"]])
        cur.executemany(
            "INSERT INTO addresses (dataset, id, customer_id, label, lines, city, state, postal_code) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [(dataset, a["id"], c["id"], a["label"], Jsonb(a["lines"]), a["city"], a["state"], a["postal_code"])
             for c in ref["customers"]["customers"] for a in c["addresses"]])
        rows = []
        for p in ref["catalog"]["products"]:
            packs = [{"unit": k["unit"], "base_units": k["base_units"],
                      "allow_fractional": k.get("allow_fractional", False)} for k in p["packaging"]]
            size = next(k["base_units"] for k in packs if k["unit"] == p["price_unit"])
            rows.append((dataset, p["sku"], p["description"], p["status"], p["base_unit"], p["price_unit"],
                         size, Jsonb(packs)))
        cur.executemany("INSERT INTO products (dataset, sku, description, status, base_unit, price_unit, "
                        "price_unit_size, packaging) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", rows)
        cur.executemany("INSERT INTO prices (dataset, customer_id, sku, price_unit, unit_price) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        [(dataset, p["customer_id"], p["sku"], p["price_unit"], p["unit_price"])
                         for p in ref["prices"]["prices"]])
        cur.executemany("INSERT INTO stock (dataset, sku, on_hand) VALUES (%s, %s, %s)",
                        [(dataset, s["sku"], s["on_hand"]) for s in ref["inventory"]["levels"]])


def _meta(conn: psycopg.Connection, dataset: str) -> dict:
    return conn.execute("SELECT id AS dataset, reference_version, catalog_version, price_version "
                        "FROM datasets WHERE id = %s", (dataset,)).fetchone()


RESET_LOCK = 7480002   # one key for every dataset reset in this sandbox database (migrations use 7480001)


def seed_new_dataset(conn: psycopg.Connection, version: str = "v1") -> str:
    """Retire the current dataset (if any) and seed a fresh one. One transaction."""
    dataset = f"harbor-{version}-{datetime.now(UTC):%Y%m%d}-{uuid.uuid4().hex[:6]}"
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (RESET_LOCK,))
        conn.execute("SELECT id FROM datasets WHERE retired_at IS NULL FOR UPDATE")
        conn.execute("UPDATE datasets SET retired_at = now() WHERE retired_at IS NULL")
        _insert_dataset(conn, dataset, version)
    return dataset


SEEDED, ALREADY_CURRENT, RETIRED_FOREVER, STALE = "SEEDED", "ALREADY_CURRENT", "RETIRED_FOREVER", "STALE_RESET"


def seed_named(conn: psycopg.Connection, dataset: str, expect_current: str,
               version: str = "v1") -> tuple[str, dict]:
    """Compare-and-set (ADR 0031 section 4.2), one transaction holding the current row FOR UPDATE (a create holds it
    FOR SHARE while it writes, so a create commits before the retirement or is refused after it):

    - current = `dataset`: ALREADY_CURRENT, nothing written (a replay);
    - `dataset` exists, retired: RETIRED_FOREVER, nothing written;
    - current = `expect_current`: retire it, seed `dataset`: SEEDED;
    - otherwise: STALE_RESET with the actual current dataset, nothing written."""
    with conn.transaction():
        # Every reset takes this lock first, so resets run one at a time. Under READ COMMITTED each statement after
        # it sees the previous reset's commit whole: never the retirement without the dataset it seeded.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (RESET_LOCK,))
        current = conn.execute("SELECT id FROM datasets WHERE retired_at IS NULL FOR UPDATE").fetchone()
        current = current["id"] if current else None
        if current == dataset:
            return ALREADY_CURRENT, {**_meta(conn, dataset), "current": dataset}
        named = conn.execute("SELECT retired_at FROM datasets WHERE id = %s", (dataset,)).fetchone()
        if named is not None and named["retired_at"] is not None:
            return RETIRED_FOREVER, {"dataset": dataset, "current": current}
        if named is not None:   # active but not the current row: impossible under the lock, so never a refutation
            raise RuntimeError(f"dataset {dataset} is active but not current")
        if current != expect_current:
            return STALE, {"dataset": dataset, "expect_current": expect_current, "current": current}
        conn.execute("UPDATE datasets SET retired_at = now() WHERE id = %s", (current,))
        _insert_dataset(conn, dataset, version)
        return SEEDED, {**_meta(conn, dataset), "current": dataset, "retired": current}


def main() -> None:
    """python -m sandbox_erp.seed [--reset | --dataset ID --expect-current ID]: migrate, then seed a dataset if none
    is current. --reset retires the current one (refused when SANDBOX_RESET_OWNER is set: an owned sandbox resets
    only by compare-and-set, normally through its owner's audited reset)."""
    parser = argparse.ArgumentParser(description="Migrate the sandbox database and seed a dataset.")
    parser.add_argument("--reset", action="store_true", help="retire the current dataset and seed a new one")
    parser.add_argument("--dataset", help="seed this named dataset (compare-and-set)")
    parser.add_argument("--expect-current", help="the dataset that must be current for --dataset to seed")
    args = parser.parse_args()
    url = os.environ["SANDBOX_DATABASE_URL"]
    migrate(url)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        current = current_dataset(conn)
        if args.dataset:
            if not args.expect_current:
                parser.error("--dataset needs --expect-current")
            print(seed_named(conn, args.dataset, args.expect_current))
        elif args.reset:
            if os.environ.get("SANDBOX_RESET_OWNER"):
                parser.error("this sandbox has an owner: reset with --dataset and --expect-current")
            print(seed_new_dataset(conn))
        else:
            print(seed_new_dataset(conn) if current is None else f"{current} (already current)")


if __name__ == "__main__":
    main()
