"""The worker's stop contract (RC1-863): a stop during a step settles that step and claims nothing afterward,
an idle wait is interrupted promptly, and the documented termination grace covers the worst bounded step."""

import threading
import time

from harbor import cost_telemetry, erp_facts, submit_worker, worker


def test_stop_during_a_step_prevents_any_further_step():
    stop = threading.Event()
    calls = []

    def step() -> bool:
        calls.append(1)
        stop.set()   # the signal arrives while this step is still settling
        return True

    assert worker.run_until_stopped(stop, step) == 1
    assert len(calls) == 1


def test_idle_wait_is_interrupted_by_stop():
    stop = threading.Event()

    def step() -> bool:
        return False   # every queue is empty

    threading.Timer(0.2, stop.set).start()
    t0 = time.monotonic()
    steps = worker.run_until_stopped(stop, step, poll_seconds=30)
    assert time.monotonic() - t0 < 5, "the idle wait must end when stop is set, not at the poll interval"
    assert steps >= 1


def test_once_runs_exactly_one_step():
    assert worker.run_until_stopped(threading.Event(), lambda: True, once=True) == 1


def test_termination_grace_covers_the_worst_bounded_step():
    """The deployment grace (Fly kill_timeout, Kubernetes terminationGracePeriodSeconds) is derived from the
    real bounds; raising any of them must force SHUTDOWN_GRACE_SECONDS to be re-derived, so this pins the math."""
    worst_step = max(
        # Extraction: two attempts at the client timeout fit inside one lease by design.
        2 * worker.CLIENT_TIMEOUT_S,
        # Validation: two ERP reads, each with its retries and backoff.
        2 * (erp_facts.ATTEMPTS * erp_facts.READ_TIMEOUT_SECONDS + sum(erp_facts.BACKOFF_SECONDS)),
        # Submission and conflict lookups: one bounded call each.
        submit_worker.CREATE_TIMEOUT_SECONDS,
    )
    sender_drain = 4 * cost_telemetry.SEND_TIMEOUT_S   # Sender.stop's bounded join
    margin = 60                                        # claim, parsing and commit work around the remote calls
    assert worker.SHUTDOWN_GRACE_SECONDS >= worst_step + sender_drain + margin
