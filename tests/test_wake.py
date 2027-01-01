"""The worker's idle mode and its wake signal (RC1-887, ADR 0052), without a database."""

import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from harbor import wake, worker

FLY = tomllib.loads((Path(__file__).resolve().parent.parent / "fly.toml").read_text())


class Loop:
    """run_until_stopped in a thread with short times; `steps` records when each step ran."""

    def __init__(self, *, active=0.0, idle=30.0, next_due=lambda: None, work=()):
        self.stop, self.bell, self.steps, self.work = threading.Event(), threading.Event(), [], list(work)
        self.thread = threading.Thread(target=worker.run_until_stopped, args=(self.stop, self.step), kwargs=dict(
            poll_seconds=0.05, bell=self.bell, next_due=next_due, active_seconds=active, idle_seconds=idle))

    def step(self) -> bool:
        self.steps.append(time.monotonic())
        return self.work.pop(0) if self.work else False

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(5)
        assert not self.thread.is_alive()


def until(condition, seconds=5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_an_idle_worker_stops_stepping_until_the_bell_rings():
    with Loop() as loop:
        assert until(lambda: len(loop.steps) == 1)
        time.sleep(0.5)   # ten poll intervals
        assert len(loop.steps) == 1
        loop.bell.set()
        assert until(lambda: len(loop.steps) >= 2)


def test_it_keeps_polling_through_the_active_window():
    with Loop(active=0.5) as loop:
        assert until(lambda: len(loop.steps) >= 4)


def test_scheduled_work_wakes_it_without_a_signal():
    with Loop(next_due=lambda: 0.3) as loop:
        assert until(lambda: len(loop.steps) >= 2)
        assert loop.steps[1] - loop.steps[0] >= 0.25


def test_a_lost_signal_is_caught_by_the_safety_poll():
    with Loop(idle=0.3) as loop:
        assert until(lambda: len(loop.steps) >= 2)


def test_overdue_work_never_spins():
    with Loop(next_due=lambda: 0.0) as loop:
        time.sleep(0.5)
        assert len(loop.steps) <= 12   # poll_seconds apart


def test_a_ring_during_a_step_is_not_lost():
    stop, bell, steps = threading.Event(), threading.Event(), []

    def step() -> bool:
        steps.append(1)
        if len(steps) == 1:
            bell.set()   # the signal lands after this step already looked at the queue
        else:
            stop.set()
        return False

    threading.Timer(5, stop.set).start()
    assert worker.run_until_stopped(stop, step, bell=bell, poll_seconds=0.05, active_seconds=0) == 2


def test_stop_interrupts_the_idle_wait():
    with Loop() as loop:
        assert until(lambda: len(loop.steps) == 1)
        t0 = time.monotonic()
        loop.stop.set()
        loop.thread.join(5)
        assert time.monotonic() - t0 < 2


def test_ring_reaches_the_listener_and_other_paths_do_not():
    bell = threading.Event()
    server = wake.listen(0, bell)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert httpx.post(f"{base}/other").status_code == 404 and not bell.is_set()
        assert httpx.get(f"{base}/wake").status_code == 501 and not bell.is_set()
        assert wake.ring(f"{base}/wake") and bell.is_set()
    finally:
        server.shutdown()
        server.server_close()


def test_ring_gives_up_quietly_when_no_worker_answers(monkeypatch, caplog):
    monkeypatch.setattr(wake, "RING_BACKOFF_S", (0.0, 0.0))
    assert wake.ring("http://127.0.0.1:1/wake") is False
    assert "WORKER_WAKE_FAILED" in caplog.text


def test_fly_sets_both_ends_of_the_signal_and_its_check_leaves_the_database_alone():
    """One without the other strands work until the safety poll."""
    url = urlsplit(FLY["env"]["HARBOR_WORKER_WAKE_URL"])
    assert url.port == int(FLY["env"]["HARBOR_WORKER_WAKE_PORT"]) and url.path == wake.PATH
    assert url.hostname == f"worker.process.{FLY['app']}.internal" and "worker" in FLY["processes"]
    assert [c["path"] for c in FLY["http_service"]["checks"]] == ["/healthz"]
    assert "worker" not in FLY["http_service"]["processes"]


def test_the_idle_wait_is_long_enough_for_neon_to_suspend():
    assert worker.IDLE_SECONDS > 2 * 300   # Neon's free plan suspends after 300 s without activity
