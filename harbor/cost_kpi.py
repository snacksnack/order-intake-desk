"""The cost KPIs, from the database alone (RC1-754, ADR 0033, docs/rc1-754-inventory.md section 2).

The app's record is the source of truth: these functions read `model_calls`, `cases` and `submission_intents` and
nothing else. Datadog receives what they compute (harbor.cost_telemetry); nothing here ever reads Datadog.

- Cost per intake: every model call for the case, priced as the guard prices it: settled rows at their cost (a
  billing-unknown timeout was settled at its worst case), reserved-but-unsettled rows at their worst case.
- Cost per confirmed order, per dataset epoch: all model spend of the epoch's cases, confirmed or not, divided by
  the epoch's submission intents in status `confirmed`.
"""

from dataclasses import dataclass
from decimal import Decimal

import psycopg

from harbor.cost import Budget
from harbor.revisions import reference

BILLING_UNKNOWN_MARKER = "(billing unknown: charged at worst case)"
# A call was sent (or may have been) when its request was counted and the guard did not refuse it. Rows inserted
# already settled at $0 (refused by the guard, or token counting failed) were never sent.
SENT = "(m.result IS DISTINCT FROM 'not_sent' AND m.counted_prompt_tokens IS NOT NULL)"
BILLING_UNKNOWN = f"(m.billing_unknown OR m.detail LIKE '%%{BILLING_UNKNOWN_MARKER}')"

MEDIA_FORMATS = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "message/rfc822": "eml",
}
FINAL_OUTCOMES = ("draft", "over_budget", "refused", "needs_manual")


@dataclass(frozen=True)
class IntakeCost:
    case_id: str
    cost_usd: Decimal
    settled_usd: Decimal
    unsettled_reserved_usd: Decimal
    billing_unknown_usd: Decimal
    calls_sent: int
    models: tuple[str, ...]


_INTAKE = f"""
SELECT c.id::text AS case_id,
       coalesce(sum(coalesce(m.cost_usd, m.worst_case_usd)), 0)                          AS cost_usd,
       coalesce(sum(m.cost_usd), 0)                                                       AS settled_usd,
       coalesce(sum(m.worst_case_usd) FILTER (WHERE m.state = 'reserved'), 0)             AS unsettled_reserved_usd,
       coalesce(sum(m.cost_usd) FILTER (WHERE m.state = 'settled' AND {BILLING_UNKNOWN}), 0) AS billing_unknown_usd,
       count(m.id) FILTER (WHERE {SENT})                                                  AS calls_sent,
       coalesce(array_agg(DISTINCT m.model ORDER BY m.model) FILTER (WHERE {SENT}), '{{}}') AS models
FROM cases c LEFT JOIN model_calls m ON m.case_id = c.id
"""


def _intake(row: dict) -> IntakeCost:
    return IntakeCost(row["case_id"], Decimal(row["cost_usd"]), Decimal(row["settled_usd"]),
                      Decimal(row["unsettled_reserved_usd"]), Decimal(row["billing_unknown_usd"]),
                      row["calls_sent"], tuple(row["models"]))


def intake_cost(conn: psycopg.Connection, case_id: str) -> IntakeCost:
    row = conn.execute(_INTAKE + "WHERE c.id = %s GROUP BY c.id", (case_id,)).fetchone()
    if row is None:
        raise LookupError(f"no case {case_id}")
    return _intake(row)


def intake_costs(conn: psycopg.Connection, epoch: int | None = None) -> list[IntakeCost]:
    where, args = ("WHERE c.dataset_epoch = %s", (epoch,)) if epoch is not None else ("", ())
    return [_intake(r) for r in conn.execute(_INTAKE + where + " GROUP BY c.id ORDER BY c.id", args).fetchall()]


@dataclass(frozen=True)
class EpochCost:
    epoch: int
    spend_usd: Decimal
    confirmed_orders: int

    @property
    def cost_per_confirmed_order_usd(self) -> Decimal | None:
        return self.spend_usd / self.confirmed_orders if self.confirmed_orders else None


def epoch_costs(conn: psycopg.Connection) -> list[EpochCost]:
    """Per dataset epoch. Spend and orders are counted in separate subqueries, so neither multiplies the other."""
    rows = conn.execute(
        "SELECT e.epoch, "
        "  (SELECT coalesce(sum(coalesce(m.cost_usd, m.worst_case_usd)), 0) FROM model_calls m "
        "     JOIN cases c ON c.id = m.case_id WHERE c.dataset_epoch = e.epoch) AS spend_usd, "
        "  (SELECT count(*) FROM submission_intents i "
        "     WHERE i.dataset_epoch = e.epoch AND i.status = 'confirmed') AS confirmed_orders "
        "FROM (SELECT DISTINCT dataset_epoch AS epoch FROM cases) e ORDER BY e.epoch").fetchall()
    return [EpochCost(r["epoch"], Decimal(r["spend_usd"]), r["confirmed_orders"]) for r in rows]


def epoch_cost(conn: psycopg.Connection, epoch: int) -> EpochCost:
    return next((e for e in epoch_costs(conn) if e.epoch == epoch), EpochCost(epoch, Decimal(0), 0))


# --- tags (ADR 0033 section 3): closed sets only ---------------------------------------------------------------------

@dataclass(frozen=True)
class IntakeTags:
    outcome: str
    format: str
    customer: str
    model: str
    attempt_count: str
    size_band: str
    pages: int
    lines: int

    def as_list(self) -> list[str]:
        return [f"outcome:{self.outcome}", f"format:{self.format}", f"customer:{self.customer}",
                f"model:{self.model}", f"attempt_count:{self.attempt_count}", f"size_band:{self.size_band}"]


def intake_format(conn: psycopg.Connection, case_id: str) -> str:
    row = conn.execute("SELECT c.channel, a.media_type FROM cases c "
                       "LEFT JOIN case_artifacts ca ON ca.case_id = c.id AND ca.position = 1 "
                       "LEFT JOIN artifacts a ON a.sha256 = ca.artifact_sha256 WHERE c.id = %s", (case_id,)).fetchone()
    if row is None:
        raise LookupError(f"no case {case_id}")
    if row["channel"] == "paste":
        return "paste"
    return MEDIA_FORMATS.get((row["media_type"] or "").split(";")[0].strip().lower(), "other")


def intake_customer(conn: psycopg.Connection, case_id: str) -> str:
    """The resolved customer of revision 1 as a reference id. Anything not in the reference directory is
    `unresolved`, so a tag value can never be text from the document; no draft is `none`."""
    row = conn.execute("SELECT payload #>> '{resolution,customer,customer_id}' AS customer_id FROM revisions "
                       "WHERE case_id = %s AND number = 1", (case_id,)).fetchone()
    if row is None:
        return "none"
    known = {c.id for c in reference().customers}
    return row["customer_id"] if row["customer_id"] in known else "unresolved"


def attempt_bucket(calls_sent: int) -> str:
    return str(calls_sent) if calls_sent < 3 else "3_plus"


def model_tag(models: tuple[str, ...]) -> str:
    return models[0] if len(models) == 1 else ("none" if not models else "mixed")


def size_band(budget: Budget, pages: int, lines: int) -> str:
    return "reference" if pages <= budget.ref_pages and lines <= budget.ref_lines else "scaled"


def intake_tags(conn: psycopg.Connection, budget: Budget, case_id: str, cost: IntakeCost, outcome: str,
                pages: int, lines: int) -> IntakeTags:
    if outcome not in FINAL_OUTCOMES:
        raise ValueError(f"{outcome} is not a model-final outcome")
    return IntakeTags(outcome, intake_format(conn, case_id), intake_customer(conn, case_id), model_tag(cost.models),
                      attempt_bucket(cost.calls_sent), size_band(budget, pages, lines), pages, lines)


# --- reporting -----------------------------------------------------------------------------------------------------

def percentile(values: list[Decimal], p: float) -> Decimal | None:
    """Nearest rank: the smallest value with at least p% of the sample at or below it."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * p // 100))
    return ordered[int(rank) - 1]
