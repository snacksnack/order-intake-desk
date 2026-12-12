"""RC1-754 (ADR 0033 section 5): cost per confirmed order, per dataset epoch, from the app and as emitted.

A fresh epoch per test (fresh_dataset, autouse): one order approved and confirmed by the sandbox, then one case
that spent money and was never approved. The spend of both divides by the one confirmed order.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

from decimal import Decimal

from harbor.cost_kpi import epoch_cost
from harbor.cost_telemetry import ORDER_GAUGES
from harbor.db import connect
from tests.integration.telemetry.test_canary import api, approved, drafted, new_canary, responses, server  # noqa: F401
from tests.integration.test_cost_telemetry import emitted
from tests.integration.test_sandbox_erp import API, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import go
from tests.integration.test_submit_worker import erp, fresh_dataset  # noqa: F401
from tests.integration.test_worker import empty_queue  # noqa: F401  (autouse fixture)


def epoch_of(settings, case_id) -> int:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT dataset_epoch FROM cases WHERE id = %s", (case_id,)).fetchone()["dataset_epoch"]


def independent(settings, epoch) -> tuple[Decimal, int]:
    """Straight from the rows: the epoch's spend, and its intents the destination confirmed."""
    with connect(settings.database_url) as conn:
        spend = conn.execute("SELECT coalesce(sum(coalesce(m.cost_usd, m.worst_case_usd)), 0) AS s FROM model_calls m "
                             "JOIN cases c ON c.id = m.case_id WHERE c.dataset_epoch = %s", (epoch,)).fetchone()["s"]
        orders = conn.execute("SELECT count(*) AS n FROM submission_intents WHERE dataset_epoch = %s "
                              "AND status = 'confirmed'", (epoch,)).fetchone()["n"]
    return Decimal(spend), orders


def gauges(capture) -> dict[str, float]:
    [body] = capture.of("series")
    return {s["metric"]: s["points"][0]["value"] for s in body["series"]}


def test_cost_per_confirmed_order_divides_the_epochs_spend_by_its_confirmed_orders(api, settings, sandbox, erp):
    case_id, _ = approved(api, settings, erp, new_canary())
    assert go(settings, erp).action == "submitted"
    unapproved = drafted(api, settings, new_canary())   # spends, is never approved: still in the numerator
    epoch = epoch_of(settings, case_id)
    assert epoch_of(settings, unapproved) == epoch

    spend, orders = independent(settings, epoch)
    with connect(settings.database_url) as conn:
        kpi = epoch_cost(conn, epoch)
        approved_spend = conn.execute("SELECT sum(cost_usd) AS s FROM model_calls WHERE case_id = %s",
                                      (case_id,)).fetchone()["s"]
    assert orders == 1 and kpi.confirmed_orders == 1
    assert kpi.spend_usd == spend > approved_spend > 0
    assert kpi.cost_per_confirmed_order_usd == spend   # two cases' spend over one order

    for sent in (gauges(emitted(settings, case_id)), gauges(emitted(settings, unapproved))):
        assert sent[ORDER_GAUGES[0]] == float(spend) and sent[ORDER_GAUGES[1]] == 1.0
        assert sent[ORDER_GAUGES[2]] == float(spend)
