"""Measurement (RC1-749): lost responses, throttles, outages, crashes and concurrent workers, injected into real
approved submissions, counted at the destination. No model spend.

Every case goes through the production path: a pasted order, the (stubbed) extraction worker, corrections,
validation against the sandbox's live facts, the approval API (approval, intent and job in one transaction), then the
submission worker's claims, attempts, lookups and recovery transitions until the case settles. Each case gets a fresh
destination dataset (fresh stock, no orders) and its own PO, so no case's order or stock can decide another's: one
logical order per case.

Counted from the destination's tables (orders, reservations, received requests) and Harbor's evidence rows:
- lost responses injected: the destination committed and Harbor did not get that answer (dropped after commit, lost
  in transit with lookups lagging, killed after the answer arrived);
- orders per logical order, reservations against the approved base quantities, keys per intent;
- cases shown submitted, and whether each one's confirmation names a verified receipt of its own intent.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import uuid
from collections import Counter

from harbor.db import connect
from harbor.worker import work_one
from tests.integration.conftest import harbor_reset
from tests.integration.test_approval import approver_settings, client  # noqa: F401
from tests.integration.test_corrections import order, text_for
from tests.integration.test_sandbox_erp import admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (
    HELD_COMMIT_SECONDS,
    LOSE,
    Paused,
    Scripted,
    fresh,
    take_over,
    until_lease_expired,
    until_settled,
)
from tests.integration.test_submit_worker import _kill, approve, destination, expire_lease, fault
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse)
from tests.test_extraction import response

REPEATS = 3
# Measured 2026-12-10 on local Postgres and the sandbox (ADR 0021). Pinned so the test cannot pass with zero.
EXPECTED = {"cases": 21, "lost_responses_injected": 9, "orders": 21, "duplicate_orders": 0,
            "submitted": 21, "submitted_without_own_verified_receipt": 0, "keys_per_intent_max": 1}


def _new_case(client, settings, store) -> str:
    po = f"RM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    return case_id


def _settle(settings, case_id, adapter):
    results = until_settled(settings, case_id, adapter)
    assert results[-1] is not None and results[-1].action == "submitted", results


def _dropped_after_commit(settings, sandbox, http, case_id, intent):
    fault(http, intent, "drop_response_after_commit", hold_seconds=0)
    _settle(settings, case_id, fresh(sandbox))
    return 1


def _lost_in_transit_with_lagging_lookup(settings, sandbox, http, case_id, intent):
    fault(http, intent, "delay_lookup_visibility", seconds=120)
    _settle(settings, case_id, Scripted(sandbox, sends=[LOSE]))
    return 1


def _killed_after_the_answer(settings, sandbox, http, case_id, intent):
    _kill(settings, sandbox, "sent")
    expire_lease(settings, case_id)
    _settle(settings, case_id, fresh(sandbox))
    return 1


def _throttled(settings, sandbox, http, case_id, intent):
    admin(http, "/admin/faults", kind="temporary_429", external_ref=intent["external_ref"], params={"retry_after": 1},
          times=3)
    _settle(settings, case_id, fresh(sandbox))
    return 0


def _outage(settings, sandbox, http, case_id, intent):
    admin(http, "/admin/faults", kind="transient_5xx", external_ref=intent["external_ref"], params={"status": 503},
          times=2)
    _settle(settings, case_id, fresh(sandbox))
    return 0


def _two_workers(settings, sandbox, http, case_id, intent):
    fault(http, intent, "delay_before_commit", seconds=HELD_COMMIT_SECONDS)
    a = Paused(settings, fresh(sandbox), "started", lease=1)
    a.gate.set()
    until_lease_expired(settings, case_id)
    assert take_over(settings, fresh(sandbox)).action == "submitted"
    a.thread.join(60)
    assert a.results[0].action == "stale"
    return 0


def _replayed_concurrently(settings, sandbox, http, case_id, intent):
    fault(http, intent, "replay_concurrently")
    _settle(settings, case_id, fresh(sandbox))
    return 0


SCENARIOS = (_dropped_after_commit, _lost_in_transit_with_lagging_lookup, _killed_after_the_answer, _throttled,
             _outage, _two_workers, _replayed_concurrently)


def test_measured_recovery_under_injected_faults_makes_one_verified_order_per_approval(client, settings, store,
                                                                                      sandbox, http):
    counts = Counter()
    per_scenario = Counter()
    for scenario in SCENARIOS:
        for _ in range(REPEATS):
            harbor_reset(settings, sandbox)
            erp = fresh(sandbox)
            case_id = _new_case(client, settings, store)
            intent = approve(client, settings, case_id, erp)
            counts["lost_responses_injected"] += scenario(settings, sandbox, http, case_id, intent)
            truth = destination(sandbox, intent["external_ref"])
            base = sum(ln["base_quantity"] for ln in intent["command"]["lines"])
            assert truth["reserved"] == base * len(truth["orders"])
            counts["cases"] += 1
            counts["orders"] += len(truth["orders"])
            counts["duplicate_orders"] += max(len(truth["orders"]) - 1, 0)
            counts["keys_per_intent_max"] = max(counts["keys_per_intent_max"],
                                                len({r["idempotency_key"] for r in truth["received"]}))
            with connect(settings.database_url) as conn:
                row = conn.execute(
                    "SELECT c.status, i.status AS intent, "
                    "  coalesce((SELECT o.verified AND a.intent_id = i.id FROM submission_attempt_outcomes o "
                    "            JOIN submission_attempts a ON a.id = o.attempt_id "
                    "            WHERE o.attempt_id = i.confirmed_attempt_id), "
                    "           (SELECT o.verified AND l.intent_id = i.id FROM submission_lookup_outcomes o "
                    "            JOIN submission_lookups l ON l.id = o.lookup_id "
                    "            WHERE o.lookup_id = i.confirmed_lookup_id), false) AS own_verified "
                    "FROM cases c JOIN submission_intents i ON i.case_id = c.id WHERE c.id = %s",
                    (case_id,)).fetchone()
            if row["status"] == "submitted":
                counts["submitted"] += 1
                counts["submitted_without_own_verified_receipt"] += 0 if row["own_verified"] else 1
            per_scenario[scenario.__name__] += 1
    measured = {k: counts[k] for k in EXPECTED}   # zero counts included explicitly
    assert measured == EXPECTED, measured
    assert set(per_scenario.values()) == {REPEATS}
