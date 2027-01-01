"""The idle worker against real Postgres (RC1-887, ADR 0052): what schedules a wake, which requests ring, and one
intake picked up by an idle worker through the real signal."""

import threading
import time
import uuid
from dataclasses import replace

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import wake
from harbor.api import app as api
from harbor.worker import next_due_seconds, run_until_stopped, work_one
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401
from tests.test_extraction import payload, response


def set_job(settings, case_id, sql):
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(f"UPDATE jobs SET {sql} WHERE case_id = %s", (case_id,))


@pytest.fixture
def rings(monkeypatch):
    seen = []
    monkeypatch.setattr(api, "ring_soon", seen.append)
    return seen


def waking_client(settings, store, url="http://worker/wake", **kw):
    return TestClient(api.create_app(replace(settings, worker_wake_url=url, **kw), store), headers=SAME_ORIGIN)


def test_queued_work_is_due_now_and_finished_work_is_not(client, settings):
    assert next_due_seconds(settings.database_url) is None
    case_id = paste(client)
    assert next_due_seconds(settings.database_url) == 0
    set_job(settings, case_id, "state = 'done'")
    assert next_due_seconds(settings.database_url) is None


def test_a_running_lease_schedules_a_wake(client, settings):
    case_id = paste(client)
    set_job(settings, case_id, "state = 'running', lease_until = now() + interval '200 seconds'")
    assert 190 < next_due_seconds(settings.database_url) <= 200
    # Just expired: still reported, in case the last poll ran a moment before it did.
    set_job(settings, case_id, "state = 'running', lease_until = now() - interval '5 seconds'")
    assert next_due_seconds(settings.database_url) == 0


def test_only_writes_that_reach_a_handler_ring(settings, store, rings):
    client = waking_client(settings, store)
    case_id = paste(client)
    assert rings == ["http://worker/wake"]
    client.get(f"/api/cases/{case_id}")
    client.get("/readyz")
    assert client.post("/api/intakes/paste", json={"text": "x"}, headers={"Origin": "https://evil.example"}
                       ).status_code == 403
    assert len(rings) == 1


def test_a_write_refused_by_auth_does_not_ring(settings, store, rings):
    client = waking_client(settings, store, auth_mode="")
    assert client.post(f"/api/cases/{uuid.uuid4()}/resume").status_code == 401
    assert rings == []


def test_without_the_setting_nothing_rings(client, rings):
    paste(client)
    assert rings == []


def test_an_idle_worker_picks_up_an_intake_through_the_signal(settings, store):
    stop, bell, polls = threading.Event(), threading.Event(), []
    model = stub(response(payload()))

    def step() -> bool:
        polls.append(time.monotonic())
        return work_one(settings, store, model, BUDGET, SNAPSHOT)

    server = wake.listen(0, bell)
    worker = threading.Thread(target=run_until_stopped, args=(stop, step), kwargs=dict(
        poll_seconds=0.1, bell=bell, next_due=lambda: next_due_seconds(settings.database_url), active_seconds=0,
        idle_seconds=600))
    worker.start()
    try:
        time.sleep(1.0)
        assert len(polls) == 1, "idle: one poll, then no queries"
        client = waking_client(settings, store, f"http://127.0.0.1:{server.server_port}/wake")
        case_id = paste(client)
        end = time.monotonic() + 10
        while (status := client.get(f"/api/cases/{case_id}").json()["case"]["status"]) != "draft_ready":
            assert time.monotonic() < end, f"still {status}: the signal did not wake the worker"
            time.sleep(0.1)
    finally:
        stop.set()
        worker.join(10)
        server.shutdown()
        server.server_close()
