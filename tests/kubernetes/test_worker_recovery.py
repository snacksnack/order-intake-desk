"""RC1-874: worker-loss recovery and fencing on REAL Pods, with the real lease intervals (120s submission).

Nothing here edits job state, leases or fencing tokens (the runbook forbids it): abrupt loss is proven by
force-killing the specific Pod inside the destination's own commit window (a deterministic sandbox fault with a
ground-truth event), and reclaim happens only after the real lease expires. Timings: claim poll 2s, submission
lease 120s, worker HTTP create timeout 10s - the deadlines below include them."""

import time

from tests.kubernetes import harness

SUBMISSION_LEASE = 120


def test_graceful_termination_finishes_and_claims_nothing(cluster, api, runner_settings, harbor_dsn, sandbox_dsn,
                                                          erp_admin):
    """SIGTERM during bounded work: the in-flight submission finishes, no further job is claimed, and the
    replacement takes the waiting one."""
    case_a, case_b = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 2)
    cluster.scale_workers(1)
    for case in (case_a, case_b):
        harness.make_approvable(api, case)

    # A's response is delayed at the destination, so the single worker is inside bounded work long enough to be
    # signaled; B waits behind it (one worker runs one step at a time).
    harness.arm_fault(erp_admin, "delay_before_commit", case_a["external_ref"], {"seconds": 6})
    harness.approve(api, case_a["case_id"], case_a["preview"])
    harness.approve(api, case_b["case_id"], case_b["preview"])
    harness.wait_attempt(harbor_dsn, case_a["case_id"], 1)   # the worker is now inside A's dispatch

    cluster.scale_workers(0)                                  # SIGTERM; the drain waits for termination
    # The signaled worker finished its in-flight step and claimed nothing more: A is submitted, B untouched.
    assert harness.wait_order(sandbox_dsn, case_a["external_ref"], timeout=30)
    harness.wait_case(api, case_a["case_id"], {"submitted"}, timeout=30)
    job_b = harness.submit_job(harbor_dsn, case_b["case_id"])
    assert job_b["state"] == "queued" and job_b["attempts"] == 0, job_b

    cluster.scale_workers(1)                                  # the replacement claims the waiting job
    harness.wait_case(api, case_b["case_id"], {"submitted"}, timeout=60)
    for case in (case_a, case_b):
        truth = harness.destination(sandbox_dsn, case["external_ref"])
        ev = harness.submission_evidence(harbor_dsn, case["case_id"])
        assert len(truth["orders"]) == 1 and len(truth["received"]) == 1 and truth["reserved"] > 0, truth
        assert len(ev["attempts"]) == 1 and ev["attempts"][0]["verified"], ev


def test_abrupt_loss_after_commit_reclaimed_after_real_lease(cluster, api, runner_settings, harbor_dsn,
                                                             sandbox_dsn, erp_admin):
    """Kill the specific worker after the destination committed but before any response arrived; a replacement
    reclaims after the real 120s lease and confirms by lookup: one order, one key, a verified receipt."""
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    cluster.scale_workers(1)
    harness.make_approvable(api, case)
    ref = case["external_ref"]

    # The destination will commit the order, then hold the connection: the worker never hears the answer.
    harness.arm_fault(erp_admin, "drop_response_after_commit", ref, {"hold_seconds": 30})
    harness.approve(api, case["case_id"], case["preview"])
    harness.wait_attempt(harbor_dsn, case["case_id"], 1)
    event = harness.wait_fault_event(erp_admin, ref)          # ground truth: the order IS committed
    assert event["ground_truth"]["order_created"] is True

    (pod,) = cluster.worker_pods()
    cluster.force_kill_pod(pod)                               # inside the ~10s window before the client timeout
    killed_at = time.monotonic()
    ev = harness.submission_evidence(harbor_dsn, case["case_id"])
    assert len(ev["attempts"]) == 1 and ev["attempts"][0]["classification"] is None, \
        f"the kill missed the in-flight window: {ev}"         # no recorded outcome at the kill

    # The ReplicaSet brings a replacement, which must wait out the REAL lease before reclaiming.
    harness.wait_case(api, case["case_id"], {"submitted"}, timeout=SUBMISSION_LEASE + 120)
    waited = time.monotonic() - killed_at
    assert waited >= SUBMISSION_LEASE - 15, \
        f"reclaimed after {waited:.0f}s, before the 120s lease could have expired"

    ev = harness.submission_evidence(harbor_dsn, case["case_id"])
    truth = harness.destination(sandbox_dsn, ref)
    job = harness.submit_job(harbor_dsn, case["case_id"])
    # The replacement reclaimed the SAME job after lease expiry (claim 2, higher fence), saw the lost attempt
    # without an outcome, and confirmed by lookup: the intent names a verified FOUND lookup as its receipt.
    assert job["attempts"] == 2 and job["state"] == "done", job
    assert len(ev["attempts"]) == 1, ev                       # the killed attempt; nothing was resent
    assert ev["attempts"][0]["classification"] is None, ev    # the lost attempt never got an outcome
    assert ev["intent"]["status"] == "confirmed" and ev["intent"]["confirmed_lookup_id"] is not None, ev
    (lookup,) = ev["lookups"]
    assert lookup["id"] == ev["intent"]["confirmed_lookup_id"]
    assert lookup["classification"] == "FOUND" and lookup["verified"] is True, lookup  # the verified receipt
    assert lookup["fencing_token"] > ev["attempts"][0]["fencing_token"], ev            # written by the new fence
    assert lookup["order_id"] == event["ground_truth"]["order_id"], (lookup, event)    # ITS OWN receipt
    assert len(truth["orders"]) == 1, truth                   # exactly one destination order
    assert len({r["idempotency_key"] for r in truth["received"]}) == 1, truth  # one key per intent
    assert len(truth["received"]) == 1, truth                 # confirmation came by lookup, not a resend
    assert truth["reserved"] > 0, truth


def test_two_workers_competing_work(cluster, api, runner_settings, harbor_dsn, sandbox_dsn):
    """Two worker Pods process competing submissions; fencing and destination counts hold: one order and one
    key per intent, a single attempt each (nobody double-claimed), nothing manufactured."""
    cases = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 4)
    cluster.scale_workers(2)
    for case in cases:
        harness.make_approvable(api, case)
    for case in cases:
        harness.approve(api, case["case_id"], case["preview"])
    for case in cases:
        harness.wait_case(api, case["case_id"], {"submitted"}, timeout=120)

    keys = set()
    for case in cases:
        truth = harness.destination(sandbox_dsn, case["external_ref"])
        ev = harness.submission_evidence(harbor_dsn, case["case_id"])
        assert len(truth["orders"]) == 1 and len(truth["received"]) == 1 and truth["reserved"] > 0, truth
        assert len(ev["attempts"]) == 1 and ev["attempts"][0]["verified"], ev
        keys.add(ev["intent"]["idempotency_key"])
    assert len(keys) == len(cases)                            # one idempotency key per intent, all distinct
