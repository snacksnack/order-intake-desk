"""The one path that changes a case's business state (PRD 14, AP-06; RC1-747, ADR 0019).

`transition` locks the case row, checks where it is, and updates it under a transaction-local context that names the
case, the edge, the actor and the reason. The database trigger (migration 0009) refuses any status change without a
matching context, refuses an edge that is not in `case_transitions`, and writes the `case_events` row in the same
statement. So every successful change has its event, and a direct SQL update is refused even along an allowed edge.
"""

import json

import psycopg
from psycopg.pq import TransactionStatus


class TransitionRefused(Exception):
    def __init__(self, case_id: str, current: str | None, to: str, expected: tuple[str, ...] | None):
        want = f" (expected {', '.join(expected)})" if expected else ""
        super().__init__(f"case {case_id} is {current}, cannot move to {to}{want}")
        self.case_id, self.current, self.to, self.expected = case_id, current, to, expected


def transition(conn: psycopg.Connection, case_id: str, to: str, *, actor: str, reason: str | None = None,
               ref: dict | None = None, expect_from: tuple[str, ...] | None = None) -> str:
    """Move the case to `to` inside the caller's transaction. Returns the state it left. A case already in `to` is
    left alone (no event). `expect_from` refuses any other starting state before the database is asked."""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError("transition() runs inside a transaction")   # the context is transaction-local
    row = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,)).fetchone()
    current = None if row is None else (row["status"] if isinstance(row, dict) else row[0])
    if current is None or (expect_from is not None and current not in expect_from and current != to):
        raise TransitionRefused(case_id, current, to, expect_from)
    if current == to:
        return current
    context = {"case_id": str(case_id), "from": current, "to": to, "actor": actor, "reason": reason,
               "ref": ref or {}}
    conn.execute("SELECT set_config('harbor.transition', %s, true)", (json.dumps(context),))
    conn.execute("UPDATE cases SET status = %s WHERE id = %s", (to, case_id))
    return current
