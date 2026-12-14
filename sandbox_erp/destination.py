"""The sandbox ERP's read-only destination page (RC1-757, ADR 0046 Q4): what the ERP holds for one external reference,
as a page a viewer can read in a recording. Admin token only. It reads the simulator's own tables, including the
received-requests log, which the order API never exposes: it is a view for people, not part of the contract."""

from html import escape

import psycopg

STYLE = """
body { font: 15px/1.45 system-ui, sans-serif; margin: 2rem; color: #1d2433; max-width: 70rem; }
h1 { font-size: 1.4rem; margin: 0 0 0.25rem; } h2 { font-size: 1.05rem; margin: 1.5rem 0 0.4rem; }
.tag { display: inline-block; background: #fff3d6; border: 1px solid #c99a2e; padding: 0 0.4rem; border-radius: 3px; }
table { border-collapse: collapse; } td, th { border: 1px solid #ccd3de; padding: 0.25rem 0.6rem; text-align: left; }
th { background: #eef1f6; } code { font: 13px ui-monospace, monospace; overflow-wrap: anywhere; }
.count { font-size: 1.15rem; font-weight: 600; }
"""


def _table(headers: list[str], rows: list[list[object]]) -> str:
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>" for row in rows)
    return f"<table><tr>{head}</tr>{body or '<tr><td colspan=99>none</td></tr>'}</table>"


def render(conn: psycopg.Connection, dataset: str, external_ref: str) -> str:
    orders = conn.execute("SELECT * FROM orders WHERE dataset = %s AND external_ref = %s ORDER BY committed_at",
                          (dataset, external_ref)).fetchall()
    received = conn.execute("SELECT idempotency_key, body_sha256, received_at FROM received_requests "
                            "WHERE dataset = %s AND external_ref = %s ORDER BY id", (dataset, external_ref)).fetchall()
    keys = conn.execute("SELECT key, outcome, order_id, status_code, created_at FROM idempotency_records "
                        "WHERE dataset = %s AND external_ref = %s ORDER BY created_at",
                        (dataset, external_ref)).fetchall()
    parts = [f"<h1>Sandbox ERP: orders for <code>{escape(external_ref)}</code></h1>",
             '<p><span class="tag">Synthetic</span> Harbor Office Supply and its customers are fictional. '
             f"Dataset <code>{escape(dataset)}</code>. Read-only.</p>",
             f'<p class="count">Orders with this external reference: {len(orders)}</p>',
             f'<p class="count">Create requests received: {len(received)}</p>']
    for o in orders:
        lines = conn.execute("SELECT line_no, line_ref, sku, unit, quantity, base_quantity, price_unit, unit_price, "
                             "amount FROM order_lines WHERE order_id = %s ORDER BY line_no", (o["id"],)).fetchall()
        held = conn.execute("SELECT sku, base_quantity FROM reservations WHERE order_id = %s ORDER BY sku",
                            (o["id"],)).fetchall()
        parts += [f"<h2>Order {escape(o['id'])}</h2>",
                  _table(["Customer", "Committed at", "Subtotal"],
                         [[o["customer_id"], o["committed_at"].isoformat(timespec="seconds"), o["subtotal"]]]),
                  f"<p>Accepted payload SHA-256 <code>{escape(o['payload_sha256'].strip())}</code></p>",
                  _table(["Line", "Line ref", "SKU", "Unit", "Quantity", "Base qty", "Price unit", "Unit price",
                          "Amount"],
                         [[ln["line_no"], ln["line_ref"], ln["sku"], ln["unit"], f"{ln['quantity']:f}".rstrip("0")
                           .rstrip("."), ln["base_quantity"], ln["price_unit"] or "", ln["unit_price"], ln["amount"]]
                          for ln in lines]),
                  "<h2>Stock reserved</h2>",
                  _table(["SKU", "Base qty"], [[r["sku"], r["base_quantity"]] for r in held])]
    parts += ["<h2>Idempotency keys</h2>",
              _table(["Key", "Outcome", "Order", "Status", "At"],
                     [[k["key"], k["outcome"], k["order_id"] or "", k["status_code"],
                       k["created_at"].isoformat(timespec="seconds")] for k in keys]),
              "<h2>Create requests received (body SHA-256)</h2>",
              _table(["Idempotency key", "Body SHA-256", "At"],
                     [[r["idempotency_key"] or "", r["body_sha256"].strip(),
                       r["received_at"].isoformat(timespec="seconds")] for r in received])]
    return ("<!DOCTYPE html><html lang=en><head><meta charset=utf-8><title>Sandbox ERP: "
            f"{escape(external_ref)}</title><style>{STYLE}</style></head><body>{''.join(parts)}</body></html>")
