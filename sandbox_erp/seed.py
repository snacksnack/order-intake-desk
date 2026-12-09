"""Seed a dataset from the versioned reference files, and reset by retiring the current one (PRD SU-09)."""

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


def current_dataset(conn: psycopg.Connection) -> str | None:
    row = conn.execute("SELECT id FROM datasets WHERE retired_at IS NULL").fetchone()
    return row["id"] if row else None


def seed_new_dataset(conn: psycopg.Connection, version: str = "v1") -> str:
    """Retire the current dataset (if any) and seed a fresh one. One transaction."""
    ref = _load(version)
    dataset = f"harbor-{version}-{datetime.now(UTC):%Y%m%d}-{uuid.uuid4().hex[:6]}"
    with conn.transaction():
        conn.execute("UPDATE datasets SET retired_at = now() WHERE retired_at IS NULL")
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
    return dataset


def main() -> None:
    """python -m sandbox_erp.seed [--reset]: migrate, then seed a dataset if none is current (always with --reset)."""
    parser = argparse.ArgumentParser(description="Migrate the sandbox database and seed a dataset.")
    parser.add_argument("--reset", action="store_true", help="retire the current dataset and seed a new one")
    args = parser.parse_args()
    url = os.environ["SANDBOX_DATABASE_URL"]
    migrate(url)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        current = current_dataset(conn)
        print(seed_new_dataset(conn) if args.reset or current is None else f"{current} (already current)")


if __name__ == "__main__":
    main()
