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

import json
import os
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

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

# CI runs 3 repeats. scripts/record_fault_run.py runs more and asks for a record (RC1-757, ADR 0046 Q5).
REPEATS = int(os.environ.get("HARBOR_FAULT_RUN_REPEATS", "3"))
RECORD = os.environ.get("HARBOR_FAULT_RUN_RECORD")   # path of the JSON record to write; unset in CI
# Measured 2026-12-10 on local Postgres and the sandbox (ADR 0021), per repeat of the seven scenarios. Pinned so the
# test cannot pass with zero.
PER_REPEAT = {"cases": 7, "lost_responses_injected": 3, "lost_responses_confirmed": 3, "orders": 7,
              "duplicate_orders": 0, "submitted": 7, "submitted_without_own_verified_receipt": 0}
EXPECTED = {**{k: v * REPEATS for k, v in PER_REPEAT.items()}, "keys_per_intent_max": 1}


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
    cases: list[dict] = []
    started = datetime.now(UTC).isoformat(timespec="seconds")
    for scenario in SCENARIOS:
        for _ in range(REPEATS):
            harbor_reset(settings, sandbox)
            erp = fresh(sandbox)
            case_id = _new_case(client, settings, store)
            intent = approve(client, settings, case_id, erp)
            injected = scenario(settings, sandbox, http, case_id, intent)
            counts["lost_responses_injected"] += injected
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
                # From evidence, not by design: the destination holds the order and Harbor never recorded a
                # first-hand CREATED answer (a replayed one does not count). An injected loss counts only if this
                # holds. The concurrent-replay scenario can also end this way when the sandbox happens to answer
                # with the replay; that is a race, not an injected loss, so it is reported apart and not asserted.
                first_hand = conn.execute(
                    "SELECT count(*) AS n FROM submission_attempt_outcomes o JOIN submission_attempts a "
                    "ON a.id = o.attempt_id JOIN submission_intents i ON i.id = a.intent_id "
                    "WHERE i.case_id = %s AND o.classification = 'CREATED' AND NOT o.replayed",
                    (case_id,)).fetchone()["n"]
            measured_lost = 1 if truth["orders"] and first_hand == 0 else 0
            counts["lost_responses_confirmed"] += injected and measured_lost
            replay_only = 0 if injected else measured_lost
            if row["status"] == "submitted":
                counts["submitted"] += 1
                counts["submitted_without_own_verified_receipt"] += 0 if row["own_verified"] else 1
            per_scenario[scenario.__name__] += 1
            cases.append({"scenario": scenario.__name__.lstrip("_"), "lost_injected": injected,
                          "lost_confirmed": injected and measured_lost, "replayed_answer_only": replay_only,
                          "orders": len(truth["orders"]),
                          "status": row["status"], "own_verified_receipt": bool(row["own_verified"]),
                          "keys": len({r["idempotency_key"] for r in truth["received"]}),
                          "requests": len(truth["received"])})
    measured = {k: counts[k] for k in EXPECTED}   # zero counts included explicitly
    if RECORD:
        _write_record(Path(RECORD), measured, cases, started)
    assert measured["lost_responses_confirmed"] == measured["lost_responses_injected"], measured
    assert measured == EXPECTED, measured
    assert set(per_scenario.values()) == {REPEATS}


def _write_record(path: Path, measured: dict, cases: list[dict], started: str) -> None:
    """The run's record, written before the assertion so a failing run is kept too."""
    by_scenario: dict[str, Counter] = {}
    for c in cases:
        agg = by_scenario.setdefault(c["scenario"], Counter())
        agg["cases"] += 1
        for k in ("lost_injected", "lost_confirmed", "replayed_answer_only", "orders", "requests"):
            agg[k] += c[k]
        agg["submitted"] += c["status"] == "submitted"
    record = {
        "run_id": path.stem.removeprefix("run-"),
        "commit": os.environ.get("HARBOR_FAULT_RUN_COMMIT"),
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "environment": os.environ.get("HARBOR_FAULT_RUN_ENVIRONMENT", "local"),
        "repeats": REPEATS,
        "model": "stubbed extraction, no model spend",
        "counted_from": "sandbox orders, reservations and received_requests; Harbor attempts, outcomes and lookups",
        "headline": {"lost_responses_injected": measured["lost_responses_confirmed"],
                     "duplicate_orders": measured["duplicate_orders"],
                     "unconfirmed_orders_shown_as_done": measured["submitted_without_own_verified_receipt"]},
        "totals": measured,
        "replayed_answer_only": sum(c["replayed_answer_only"] for c in cases),
        "matches_expected": measured == EXPECTED,
        "by_scenario": {k: dict(v) for k, v in by_scenario.items()},
        "cases": cases,
    }
    path.write_text(json.dumps(record, indent=2) + "\n")
