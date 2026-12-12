"""Measurement (RC1-767): reject, reopen and re-approve, with faults on the replacement, counted at the destination.
No model spend.

Every case goes through the production path: a pasted order, the (stubbed) extraction worker, corrections,
validation, the approval API, the submission worker; then the destination's no-create rejection, the automatic
reopening in that same transaction, the reviewer's carry-forward, a fresh validation against the ERP's live facts, a
replacement approval through the API, and the worker again until the case settles. Each case gets a fresh destination
dataset and its own PO: one logical order per case.

Counted from the destination's tables (orders, reservations, received requests) and Harbor's rows:
- rejections injected (each one a verified no-create answer), reopenings, replacement approvals;
- orders per logical PO and duplicates; reservations against the final intent's approved base quantities;
- keys per intent, intents per logical PO, external references per logical PO;
- dispatches authorized under a rejected intent's key after Harbor committed its rejection (the invalidation).
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

from collections import Counter

from tests.integration.conftest import harbor_reset
from tests.integration.test_approval import approver_settings, body_from, client, preview  # noqa: F401
from tests.integration.test_corrections import NOTE, post, validate_next
from tests.integration.test_recovery_measurement import _new_case
from tests.integration.test_reopen import (
    carry,
    erp_facts,
    intents,
    no_dispatch_after_rejection,
    reapprove,
    restock,
    rows,
)
from tests.integration.test_sandbox_erp import admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (
    HELD_COMMIT_SECONDS,
    Paused,
    fresh,
    go,
    take_over,
    until_lease_expired,
    until_settled,
)
from tests.integration.test_submit_worker import approve, destination, fault, skus_of
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse)

REPEATS = 3
# Measured 2026-12-10 on local Postgres and the sandbox (ADR 0022). Pinned so the test cannot pass with zero.
EXPECTED = {"logical_pos": 15, "rejections_injected": 18, "reopenings": 18, "replacement_approvals": 18,
            "orders": 15, "duplicate_orders": 0, "submitted": 15, "external_refs_per_po_max": 1,
            "keys_per_intent_max": 1, "dispatches_after_rejection": 0, "reservation_mismatches": 0,
            "lost_responses_on_replacement": 3}


def _rejected(settings, erp, counts):
    r = go(settings, erp)
    assert r.action == "rejected" and r.detail["reopening_id"] is not None, r
    counts["rejections_injected"] += 1


def _stock(client, settings, sandbox, http, case_id, counts):
    first = approve(client, settings, case_id, fresh(sandbox))
    sku = skus_of(first)[0]
    fault(http, first, "change_stock", sku=sku, on_hand=0)
    _rejected(settings, fresh(sandbox), counts)
    assert carry(client, case_id).status_code == 201
    validate_next(settings, erp_facts(sandbox))
    assert not preview(client, case_id)["readiness"]["ready"]               # still short: blocked
    restock(http, sku)
    rev = preview(client, case_id)["revision"]["number"]
    assert client.post(f"/api/cases/{case_id}/revalidate", json={"revision": rev}).status_code == 202
    validate_next(settings, erp_facts(sandbox))
    assert client.post(f"/api/cases/{case_id}/approve",
                       json=body_from(preview(client, case_id))).status_code == 201
    _settle(settings, sandbox, case_id)


def _price(client, settings, sandbox, http, case_id, counts):
    first = approve(client, settings, case_id, fresh(sandbox))
    fault(http, first, "change_price", sku="PAP-1001", unit_price="58.00")
    _rejected(settings, fresh(sandbox), counts)
    cf = carry(client, case_id).json()["revision"]
    validate_next(settings, erp_facts(sandbox))
    accept = {"kind": "accept_authoritative_price", "line": 2, "sku": "PAP-1001", "price": "58.00",
              "price_unit": "carton", "currency": "USD", "reason": "buyer agreed to the new list price",
              "evidence": NOTE}
    assert post(client, case_id, cf["number"], [accept]).status_code == 201
    validate_next(settings, erp_facts(sandbox))
    assert client.post(f"/api/cases/{case_id}/approve",
                       json=body_from(preview(client, case_id))).status_code == 201
    _settle(settings, sandbox, case_id)


def _twice(client, settings, sandbox, http, case_id, counts):
    first = approve(client, settings, case_id, fresh(sandbox))
    fault(http, first, "reject_before_create")
    _rejected(settings, fresh(sandbox), counts)
    second = reapprove(client, settings, case_id, sandbox)
    fault(http, second, "reject_before_create")
    _rejected(settings, fresh(sandbox), counts)
    reapprove(client, settings, case_id, sandbox)
    _settle(settings, sandbox, case_id)


def _replacement_response_dropped(client, settings, sandbox, http, case_id, counts):
    first = approve(client, settings, case_id, fresh(sandbox))
    fault(http, first, "reject_before_create")
    _rejected(settings, fresh(sandbox), counts)
    second = reapprove(client, settings, case_id, sandbox)
    fault(http, second, "drop_response_after_commit", hold_seconds=0)
    counts["lost_responses_on_replacement"] += 1
    _settle(settings, sandbox, case_id)


def _replacement_two_workers(client, settings, sandbox, http, case_id, counts):
    first = approve(client, settings, case_id, fresh(sandbox))
    fault(http, first, "reject_before_create")
    _rejected(settings, fresh(sandbox), counts)
    second = reapprove(client, settings, case_id, sandbox)
    fault(http, second, "delay_before_commit", seconds=HELD_COMMIT_SECONDS)
    a = Paused(settings, fresh(sandbox), "started", lease=1)
    a.gate.set()
    until_lease_expired(settings, case_id)
    assert take_over(settings, fresh(sandbox)).action == "submitted"
    a.thread.join(60)
    assert a.results[0].action == "stale"


def _settle(settings, sandbox, case_id):
    results = until_settled(settings, case_id, fresh(sandbox))
    assert results[-1] is not None and results[-1].action == "submitted", results


SCENARIOS = (_stock, _price, _twice, _replacement_response_dropped, _replacement_two_workers)


def test_measured_reject_reopen_reapprove_makes_at_most_one_order_per_logical_po(client, settings, store, sandbox,
                                                                               http):
    counts = Counter()
    per_scenario = Counter()
    for scenario in SCENARIOS:
        for _ in range(REPEATS):
            harbor_reset(settings, sandbox)
            case_id = _new_case(client, settings, store)
            scenario(client, settings, sandbox, http, case_id, counts)

            all_ = intents(settings, case_id)
            final = all_[-1]
            refs = {i["external_ref"] for i in all_}
            truth = destination(sandbox, final["external_ref"])
            counts["logical_pos"] += 1
            counts["orders"] += len(truth["orders"])
            counts["duplicate_orders"] += max(len(truth["orders"]) - 1, 0)
            counts["external_refs_per_po_max"] = max(counts["external_refs_per_po_max"], len(refs))
            base = sum(ln["base_quantity"] for ln in final["command"]["lines"])
            ok = (len(truth["orders"]) == 1 and truth["orders"][0]["payload"] == final["command"]
                  and truth["reserved"] == base)
            counts["reservation_mismatches"] += 0 if ok else 1
            keys_by_intent = {i["idempotency_key"] for i in all_}
            received = [r["idempotency_key"] for r in truth["received"]]
            assert set(received) <= keys_by_intent                           # no key Harbor did not mint
            counts["keys_per_intent_max"] = max(counts["keys_per_intent_max"], max(
                len({a["idempotency_key"] for a in rows(settings, "SELECT idempotency_key FROM submission_attempts "
                                                                  "WHERE intent_id = %s", i["id"])}) for i in all_))
            counts["reopenings"] += rows(settings, "SELECT count(*) AS n FROM case_reopenings WHERE case_id = %s",
                                         case_id)[0]["n"]
            counts["replacement_approvals"] += len(all_) - 1
            counts["dispatches_after_rejection"] += no_dispatch_after_rejection(settings, case_id)
            status = rows(settings, "SELECT status FROM cases WHERE id = %s", case_id)[0]["status"]
            counts["submitted"] += status == "submitted" and final["id"] == intents(settings, case_id)[-1]["id"]
            per_scenario[scenario.__name__] += 1
    measured = {k: counts[k] for k in EXPECTED}   # zero counts included explicitly
    assert measured == EXPECTED, measured
    assert set(per_scenario.values()) == {REPEATS}
