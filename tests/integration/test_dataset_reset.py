"""The dataset chain (RC1-774, ADR 0031): bind, reset, completion, supersession, locks and database guards.

Each test gets its own Harbor database, cloned from a migrated template, so binds start from an empty chain and resets
never touch another test's epoch (xdist-safe). The sandbox is a stand-in (FakeSandbox) with scripted answers; the real
sandbox's compare-and-set is tested in test_sandbox_erp.py and the fencing of real submissions in
test_dataset_fencing.py.
"""

import dataclasses
import threading
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import datasets
from harbor.api.app import create_app
from harbor.datasets import SeedAnswer
from harbor.db import connect, migrate
from harbor.intake.service import TEXT_MEDIA_TYPE, accept, get_case
from tests.integration.conftest import ADMIN_URL, SAME_ORIGIN, TEST_SANDBOX_ID, FakeSandbox

OWNER, ACTOR = "harbor", "dev:local"
BOOT = "harbor-v1-boot-0001"
UNKNOWN = SeedAnswer("UNKNOWN", None, detail="timeout: ReadTimeout")


def stale(sb, dataset):
    return SeedAnswer("STALE", 409, sb.sandbox_id, "harbor-v1-someone-else")


def retired_forever(sb, dataset):
    return SeedAnswer("RETIRED_FOREVER", 409, sb.sandbox_id, sb.current)


# --- databases -------------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def template(settings):   # settings: the services are up (or the module is skipped)
    name = f"harbor_dstpl_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    migrate(ADMIN_URL.rsplit("/", 1)[0] + f"/{name}")
    yield name
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def url(template):
    """An empty chain: nothing bound."""
    name = f"harbor_ds_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    yield ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def sb():
    return FakeSandbox(BOOT)


@pytest.fixture
def bound(url, sb):
    """Epoch 1 bound to BOOT and open."""
    assert bind(url, sb)[0] == 201
    return url


def rid() -> str:
    return f"ds-{uuid.uuid4()}"


def bind(url, sb, request=None, reason="Bind the demo dataset", **kw):
    return datasets.bind(url, sb, scope=OWNER, owner_scope=OWNER, actor=ACTOR, reason=reason,
                         client_request_id=request or rid(), **kw)


def reset(url, sb, request=None, reason="Fresh demo dataset", **kw):
    return datasets.reset(url, sb, scope=OWNER, owner_scope=OWNER, actor=ACTOR, reason=reason,
                          client_request_id=request or rid(), **kw)


def complete(url, sb, event_id, request=None, reason="Finish the reset", **kw):
    return datasets.complete(url, sb, event_id, scope=OWNER, owner_scope=OWNER, actor=ACTOR, reason=reason,
                             client_request_id=request or rid(), **kw)


def rows(url, sql, *args) -> list[dict]:
    with connect(url) as conn:
        return conn.execute(sql, args).fetchall()


def n(url, table) -> int:
    return rows(url, f"SELECT count(*) AS n FROM {table}")[0]["n"]


def written(url) -> dict:
    return {t: n(url, t) for t in ("dataset_requests", "dataset_events", "dataset_seed_calls", "dataset_seed_answers",
                                   "dataset_seedings")}


def refused(code, fn, *args, **kw) -> datasets.DatasetRefused:
    with pytest.raises(datasets.DatasetRefused) as err:
        fn(*args, **kw)
    assert err.value.code == code, (err.value.code, err.value.message)
    return err.value


def head(url) -> dict:
    with connect(url) as conn:
        return datasets.head(conn)


def seeding(url, event_id) -> dict | None:
    with connect(url) as conn:
        return datasets._seeding(conn, event_id)


def answers(url, event_id) -> list[str]:
    return [r["classification"] for r in rows(url, "SELECT a.classification FROM dataset_seed_answers a JOIN "
                                                   "dataset_seed_calls c ON c.id = a.call_id WHERE c.event_id = %s "
                                                   "ORDER BY c.call_no", event_id)]


class Held:
    """Run fn in a thread that stops at one hook point until released."""

    def __init__(self, fn, point, **kw):
        self.reached, self.gate, self.out, self.err = threading.Event(), threading.Event(), [], []

        def hook(p):
            if p == point:
                self.reached.set()
                assert self.gate.wait(30)

        def run():
            try:
                self.out.append(fn(hook=hook, **kw))
            except Exception as exc:   # handed back to the test
                self.err.append(exc)

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def wait(self):
        assert self.reached.wait(30), self.err
        return self

    def release(self):
        self.gate.set()
        self.thread.join(30)
        if self.err:
            raise self.err[0]
        return self.out[0]


def wait_for_waiter(url, timeout=20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if rows(url, "SELECT count(*) AS n FROM pg_locks WHERE NOT granted AND pid IN "
                     "(SELECT pid FROM pg_stat_activity WHERE datname = current_database())")[0]["n"]:
            return
        time.sleep(0.02)
    raise AssertionError("nobody waited on a lock")


def fast_clock():
    """A monotonic clock that is past the busy deadline on its second reading."""
    ticks = iter([0.0, datasets.BUSY_SECONDS + 1] + [100.0] * 100)
    return lambda: next(ticks)


# --- bind ------------------------------------------------------------------------------------------------------------

def test_bind_opens_epoch_one_once_and_an_exact_retry_replays(url, sb):
    assert written(url)["dataset_events"] == 0
    with connect(url) as conn:
        assert datasets.approval_refusal(conn, scope=OWNER, epoch=1, facts_dataset=BOOT)[0] == "DATASET_UNBOUND"
    request = rid()
    status, out = bind(url, sb, request)
    assert status == 201 and out["outcome"] == "bound"
    ev = out["event"]
    assert (ev["kind"], ev["epoch"], ev["seq"], ev["dataset"], ev["sandbox_id"], ev["status"]) == \
        ("bind", 1, 1, BOOT, TEST_SANDBOX_ID, "open")
    assert out["state"]["open"] == {"epoch": 1, "dataset": BOOT}
    before = written(url)
    assert bind(url, sb, request)[1]["outcome"] == "replayed" and written(url) == before
    refused("REQUEST_ID_REUSED", bind, url, sb, request, reason="Another reason entirely")
    refused("ALREADY_BOUND", bind, url, sb)
    assert written(url) == before and sb.calls == []        # a bind never calls the sandbox's reset


def test_legacy_intents_naming_another_dataset_refuse_the_bind_and_a_root_reset_reconciles(url, sb):
    with psycopg.connect(url) as conn:   # history from before migration 0019: no trigger ran when it was written
        conn.execute("SET session_replication_role = replica")
        for status, dataset in (("outcome_unknown", "harbor-v1-legacy-0042"), ("confirmed", "harbor-v1-older-0001")):
            iid, case_id = uuid.uuid4(), uuid.uuid4()
            conn.execute("INSERT INTO cases (id, channel, submitted_by, scope, dataset_epoch) "
                         "VALUES (%s, 'paste', 'dev:local', 'harbor', 1)", (case_id,))
            conn.execute(
                "INSERT INTO submission_intents (id, approval_id, case_id, scope, customer_id, po_normalized, dataset, "
                "external_ref, external_ref_version, idempotency_key, command, business_sha256, command_sha256, "
                "status, confirmed_attempt_id, dataset_epoch) VALUES (%s, %s, %s, 'harbor', 'CUS-1', %s, %s, %s, "
                "'xref-1', %s, '{}', repeat('0', 64), repeat('0', 64), %s, %s, 1)",
                (iid, uuid.uuid4(), case_id, f"po-{status}", dataset, f"HOS-{status}", f"harbor-intent-{iid}", status,
                 1 if status == "confirmed" else None))
    err = refused("LEGACY_DATASET_INCONSISTENT", bind, url, sb)
    assert [i["dataset"] for i in err.detail["intents"]] == ["harbor-v1-legacy-0042"]   # terminal history is not
    assert written(url)["dataset_events"] == 0 and written(url)["dataset_requests"] == 0
    err = refused("SANDBOX_DIVERGED", reset, url, sb)        # a root reset needs the acknowledgement
    assert err.detail == {"bound": None, "observed": BOOT}
    status, out = reset(url, sb, acknowledge_current=BOOT)
    assert status == 201
    ev = out["event"]
    assert (ev["kind"], ev["seq"], ev["epoch"], ev["expect_current"], ev["divergence"]) == \
        ("reset", 1, 2, BOOT, {"bound": None, "observed": BOOT})
    with connect(url) as conn:
        assert datasets.epoch_status(conn, 1) == "retired"
        assert datasets.approval_refusal(conn, scope=OWNER, epoch=1, facts_dataset=BOOT)[0] == "DATASET_RETIRED"
    assert rows(url, "SELECT status, dataset FROM submission_intents ORDER BY status") == [
        {"status": "confirmed", "dataset": "harbor-v1-older-0001"},
        {"status": "outcome_unknown", "dataset": "harbor-v1-legacy-0042"}]   # nothing rebound or rewritten


def test_epochs_are_root_bind_one_then_predecessor_plus_one(bound, sb):
    epochs = [reset(bound, sb)[1]["event"]["epoch"] for _ in range(3)]
    assert epochs == [2, 3, 4]
    assert [(r["seq"], r["epoch"], r["kind"]) for r in rows(bound, "SELECT * FROM dataset_events ORDER BY seq")] == \
        [(1, 1, "bind"), (2, 2, "reset"), (3, 3, "reset"), (4, 4, "reset")]
    assert len({r["dataset"] for r in rows(bound, "SELECT dataset FROM dataset_events")}) == 4


# --- reset, completion, recovery -------------------------------------------------------------------------------------

def test_a_reset_opens_the_next_epoch_from_the_sandboxs_answer_and_retires_the_last(bound, sb):
    status, out = reset(bound, sb)
    assert status == 201
    ev = out["event"]
    assert (ev["epoch"], ev["expect_current"], ev["status"], ev["divergence"]) == (2, BOOT, "open", None)
    assert ev["dataset"].startswith("harbor-v1-") and sb.current == ev["dataset"]
    assert sb.calls == [(ev["dataset"], BOOT, "harbor:harbor")]
    assert [c["answer"]["classification"] for c in ev["calls"]] == ["SEEDED"]
    with connect(bound) as conn:
        assert datasets.epoch_status(conn, 1) == "retired" and datasets.epoch_status(conn, 2) == "open"
        assert datasets.approval_refusal(conn, scope=OWNER, epoch=2, facts_dataset=ev["dataset"]) is None
        assert datasets.approval_refusal(conn, scope=OWNER, epoch=2, facts_dataset=BOOT)[0] == "DATASET_MISMATCH"
        assert datasets.approval_refusal(conn, scope="other", epoch=2, facts_dataset=ev["dataset"])[0] == \
            "DATASET_NOT_OWNED"


def test_an_exact_retry_never_calls_again_and_a_reused_id_is_refused(bound, sb):
    sb.answers = [UNKNOWN]
    request = rid()
    status, out = reset(bound, sb, request)
    assert status == 202 and out["event"]["status"] == "pending"
    event_id = out["event"]["id"]
    before, calls = written(bound), list(sb.calls)
    status, again = reset(bound, sb, request)
    assert (status, again["outcome"], again["call"]["call_no"], again["call"]["answer"]["classification"]) == \
        (200, "replayed", 1, "UNKNOWN")                       # the recorded answer, not a new call
    assert written(bound) == before and sb.calls == calls
    refused("REQUEST_ID_REUSED", reset, bound, sb, request, reason="A different reason")
    refused("REQUEST_ID_REUSED", complete, bound, sb, event_id, request)   # same id, other action
    finish = rid()
    status, out = complete(bound, sb, event_id, finish)
    assert status == 201 and out["call"]["call_no"] == 2 and out["event"]["status"] == "open"
    calls = list(sb.calls)
    status, again = complete(bound, sb, event_id, finish)
    assert status == 200 and again["outcome"] == "replayed" and sb.calls == calls
    refused("REQUEST_ID_REUSED", complete, bound, sb, event_id, finish, reason="Changed my mind")


def test_one_pending_reset_and_its_crash_rows_recover_without_a_second_seeding(bound, sb):
    def seeded_but_lost(sandbox, dataset):   # the sandbox committed; the answer never reached Harbor
        sandbox.retired.add(sandbox.current)
        sandbox.current = dataset
        return UNKNOWN

    sb.answers = [seeded_but_lost]
    status, out = reset(bound, sb)
    assert status == 202
    event_id = out["event"]["id"]
    with connect(bound) as conn:
        assert datasets.approval_refusal(conn, scope=OWNER, epoch=2, facts_dataset=out["event"]["dataset"])[0] == \
            "DATASET_SEEDING_PENDING"
    refused("RESET_PENDING", reset, bound, sb)
    refused("SUPERSEDE_REFUSED", reset, bound, sb, supersedes=event_id, acknowledge_current=sb.current)  # UNKNOWN only
    status, out = complete(bound, sb, event_id)
    assert status == 201 and [c["answer"]["classification"] for c in out["event"]["calls"]] == \
        ["UNKNOWN", "ALREADY_CURRENT"]


def test_a_crash_after_commit_or_after_the_answer_is_recovered_by_a_retry(bound, sb):
    def crash(point):
        if point == "recorded":
            raise RuntimeError("killed after the event committed, before call 1 was sent")

    request = rid()
    with pytest.raises(RuntimeError):
        reset(bound, sb, request, hook=crash)
    pending = head(bound)
    assert pending["epoch"] == 2 and seeding(bound, pending["id"]) is None and sb.calls == []
    status, out = reset(bound, sb, request)                  # the exact retry: pending, never a call
    assert status == 200 and out["call"] == {**out["call"], "call_no": 1, "answer": None} and sb.calls == []

    def lost_gate(point):
        if point == "recorded_answer":
            raise RuntimeError("killed after the answer was recorded, before the gate")

    finish = rid()
    with pytest.raises(RuntimeError):
        complete(bound, sb, pending["id"], finish, hook=lost_gate)
    assert answers(bound, pending["id"]) == ["SEEDED"] and seeding(bound, pending["id"]) is None
    status, out = complete(bound, sb, pending["id"], finish)  # the exact retry publishes from the recorded answer
    assert status == 200 and out["event"]["status"] == "open" and len(sb.calls) == 1


def test_completion_calls_are_bounded(bound, sb):
    sb.answers = [UNKNOWN] * (datasets.MAX_SEED_CALLS + 1)
    event_id = reset(bound, sb)[1]["event"]["id"]
    for _ in range(datasets.MAX_SEED_CALLS - 1):
        assert complete(bound, sb, event_id)[0] == 202
    before = written(bound)
    refused("SEED_CALLS_EXHAUSTED", complete, bound, sb, event_id)
    assert written(bound) == before and len(sb.calls) == datasets.MAX_SEED_CALLS


@pytest.mark.parametrize("negative", [stale, retired_forever])
def test_a_negative_answer_can_only_be_superseded_and_the_superseded_epoch_never_opens(bound, sb, negative):
    sb.answers = [negative]
    status, out = reset(bound, sb)
    assert status == 202 and out["event"]["status"] == "refuted"
    old = out["event"]
    refused("RESET_REFUTED", complete, bound, sb, old["id"])
    refused("SANDBOX_DIVERGED", reset, bound, sb, supersedes=old["id"])
    refused("SUPERSEDE_REFUSED", reset, bound, sb, supersedes=old["id"] + 1, acknowledge_current=sb.current)
    observed = sb.current
    status, out = reset(bound, sb, supersedes=old["id"], acknowledge_current=observed)
    assert status == 201
    new = out["event"]
    assert (new["epoch"], new["supersedes"], new["expect_current"]) == (3, old["id"], observed)
    with connect(bound) as conn:
        assert datasets.epoch_status(conn, 2) == "superseded"
        assert datasets.approval_refusal(conn, scope=OWNER, epoch=2, facts_dataset=old["dataset"])[0] == \
            "DATASET_RETIRED"
    assert seeding(bound, old["id"]) is None


def test_an_out_of_band_change_is_refused_until_acknowledged(bound, sb):
    sb.current = "harbor-v1-out-of-band-7"
    err = refused("SANDBOX_DIVERGED", reset, bound, sb)
    assert err.detail == {"bound": BOOT, "observed": "harbor-v1-out-of-band-7"}
    refused("SANDBOX_DIVERGED", reset, bound, sb, acknowledge_current=BOOT)
    status, out = reset(bound, sb, acknowledge_current="harbor-v1-out-of-band-7")
    assert status == 201 and out["event"]["divergence"] == {"bound": BOOT, "observed": "harbor-v1-out-of-band-7"}


def test_another_sandbox_never_receives_the_reset_credential(bound, sb):
    other = FakeSandbox(BOOT, sandbox_id="another-sandbox")
    before = written(bound)
    refused("SANDBOX_MISMATCH", reset, bound, other)
    assert other.calls == [] and written(bound) == before
    sb.answers = [UNKNOWN]
    event_id = reset(bound, sb)[1]["event"]["id"]
    before = written(bound)
    refused("SANDBOX_MISMATCH", complete, bound, other, event_id)
    assert other.calls == [] and written(bound) == before


def test_scope_and_owner_refusals(bound, sb):
    refused("NOT_DATASET_OWNER", datasets.reset, bound, sb, scope="other", owner_scope=OWNER, actor=ACTOR,
            reason="Not mine", client_request_id=rid())
    refused("NOT_DATASET_OWNER", datasets.reset, bound, sb, scope="other", owner_scope="other", actor=ACTOR,
            reason="Not mine either", client_request_id=rid())       # configured for another scope: the chain says no
    sb.answers = [UNKNOWN]
    event_id = reset(bound, sb)[1]["event"]["id"]
    refused("NOT_DATASET_OWNER", datasets.complete, bound, sb, event_id, scope="other", owner_scope="other",
            actor=ACTOR, reason="Not mine", client_request_id=rid())


@pytest.mark.parametrize("role", ["viewer", "reviewer", "approver"])
def test_only_admin_operate_binds_resets_or_completes(url, sb, settings, store, role):
    c = TestClient(create_app(dataclasses.replace(settings, database_url=url, dev_roles=(role,)), store,
                              sandbox_control=sb), headers=SAME_ORIGIN)
    body = {"reason": "Try it", "client_request_id": rid()}
    for path in ("/api/admin/dataset-bind", "/api/admin/dataset-reset", "/api/admin/dataset-reset/1/complete"):
        assert c.post(path, json=body).status_code == 403
    assert c.get("/api/admin/dataset").status_code == 200
    assert written(url)["dataset_requests"] == 0


def test_the_api_binds_resets_completes_and_reports_both_sides(url, sb, settings, store):
    admin = TestClient(create_app(dataclasses.replace(settings, database_url=url, dev_roles=("administrator",)),
                                  store, sandbox_control=sb), headers=SAME_ORIGIN)
    r = admin.post("/api/admin/dataset-bind", json={"reason": "Bind it", "client_request_id": rid()})
    assert r.status_code == 201, r.text
    sb.answers = [UNKNOWN]
    r = admin.post("/api/admin/dataset-reset", json={"reason": "Fresh demo", "client_request_id": rid()})
    assert r.status_code == 202 and r.json()["event"]["status"] == "pending"
    event_id = r.json()["event"]["id"]
    r = admin.post("/api/admin/dataset-reset", json={"reason": "Again", "client_request_id": rid()})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "RESET_PENDING")
    r = admin.post(f"/api/admin/dataset-reset/{event_id}/complete",
                   json={"reason": "Finish", "client_request_id": rid()})
    assert r.status_code == 201, r.text
    view = admin.get("/api/admin/dataset").json()
    assert view["open"]["epoch"] == 2 and view["sandbox"] == {"sandbox_id": TEST_SANDBOX_ID,
                                                              "current": view["open"]["dataset"]}
    other = TestClient(create_app(dataclasses.replace(settings, database_url=url, dev_roles=("administrator",),
                                                      scope="other"), store, sandbox_control=sb), headers=SAME_ORIGIN)
    r = other.post("/api/admin/dataset-reset", json={"reason": "Not mine", "client_request_id": rid()})
    assert (r.status_code, r.json()["error"]["code"]) == (403, "NOT_DATASET_OWNER")
    unconfigured = TestClient(create_app(dataclasses.replace(settings, database_url=url,
                                                             dev_roles=("administrator",)), store), headers=SAME_ORIGIN)
    r = unconfigured.post("/api/admin/dataset-reset", json={"reason": "No credential", "client_request_id": rid()})
    assert (r.status_code, r.json()["error"]["code"]) == (503, "SANDBOX_NOT_CONFIGURED")


# --- races: completion against supersession --------------------------------------------------------------------------

def test_a_positive_answer_publishing_while_a_negative_lands_never_opens_the_epoch(bound, sb):
    """Calls 2 and 3 are both in flight. Call 2 answers SEEDED and its publishing holds the shared lock; call 3's STALE
    answer commits before that publishing checks for negatives. The negative wins: no gate; supersession proceeds."""
    sb.answers = [UNKNOWN]
    pending = reset(bound, sb)[1]["event"]
    gates = {p: (threading.Event(), threading.Event()) for p in ("sending", "publishing")}
    out = []

    def hook(point):
        if point in gates and not gates[point][0].is_set():
            gates[point][0].set()
            assert gates[point][1].wait(30)

    positive = threading.Thread(target=lambda: out.append(complete(bound, FakeSandbox(BOOT), pending["id"],
                                                                   hook=hook)))
    positive.start()
    assert gates["sending"][0].wait(30)                       # call 2 is recorded and not yet answered
    negative = Held(lambda hook: complete(bound, FakeSandbox(BOOT, answers=[stale]), pending["id"], hook=hook),
                    "sending").wait()                         # call 3 too
    gates["sending"][1].set()
    assert gates["publishing"][0].wait(30)                    # SEEDED recorded; publishing holds the shared lock
    status, view = negative.release()                         # STALE recorded, its own publishing finds the negative
    assert status == 202 and view["event"]["status"] == "refuted"
    gates["publishing"][1].set()
    positive.join(30)
    status, view = out[0]
    assert status == 202 and view["event"]["status"] == "refuted"
    assert answers(bound, pending["id"]) == ["UNKNOWN", "SEEDED", "STALE"]
    assert seeding(bound, pending["id"]) is None
    assert reset(bound, sb, supersedes=pending["id"], acknowledge_current=sb.current)[0] == 201


def test_a_delayed_success_after_supersession_is_recorded_and_never_opens(bound, sb):
    """Call 1 is in flight; call 2 answers STALE; a superseding reset holds the exclusive lock; then call 1's SEEDED
    answer arrives. It is recorded on call 1, and its publishing waits for the supersession and finds another head."""
    release_call_1 = threading.Event()

    def delayed(sandbox, dataset):
        assert release_call_1.wait(30)
        return SeedAnswer("SEEDED", 201, sandbox.sandbox_id, dataset)

    first = Held(lambda hook: reset(bound, FakeSandbox(BOOT, answers=[delayed]), hook=hook), "sending").wait()
    first.gate.set()                                          # let it send; the answer is held by `delayed`
    deadline = time.monotonic() + 10
    while not rows(bound, "SELECT 1 FROM dataset_seed_calls") and time.monotonic() < deadline:
        time.sleep(0.02)
    pending = head(bound)
    assert complete(bound, FakeSandbox(BOOT, answers=[stale]), pending["id"])[1]["event"]["status"] == "refuted"
    superseding = Held(lambda hook: reset(bound, sb, supersedes=pending["id"], acknowledge_current=BOOT, hook=hook),
                       "locked").wait()
    release_call_1.set()                                      # the delayed SEEDED lands while the reset holds the lock
    wait_for_waiter(bound)                                    # its publishing waits on the shared lock
    status, out = superseding.release()
    assert status == 201 and out["event"]["epoch"] == 3
    first.thread.join(30)
    status, out = first.out[0]
    assert status == 202 and out["event"]["status"] == "superseded"
    assert answers(bound, pending["id"]) == ["SEEDED", "STALE"]   # call 1's late success is kept, call 2's refusal too
    assert seeding(bound, pending["id"]) is None and head(bound)["epoch"] == 3


def test_a_gate_published_first_makes_supersession_refuse(bound, sb):
    status, out = reset(bound, sb)
    assert status == 201
    refused("SUPERSEDE_REFUSED", reset, bound, sb, supersedes=out["event"]["id"], acknowledge_current=sb.current)


# --- the lock --------------------------------------------------------------------------------------------------------

def test_a_busy_dataset_lock_refuses_after_the_deadline_and_writes_nothing(bound, sb):
    assert datasets.reset.__kwdefaults__["clock"] is time.monotonic
    before = written(bound)
    with psycopg.connect(bound) as holder:                    # an approval or dispatch in progress
        holder.execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", (datasets.LOCK_NAMESPACE, datasets.LOCK_KEY))
        refused("RESET_BUSY", reset, bound, sb, clock=fast_clock(), sleep=lambda _: None)
        refused("RESET_BUSY", reset, bound, sb, supersedes=None, clock=fast_clock(), sleep=lambda _: None)
    assert written(bound) == before and sb.calls == []


def _holder_locks(url) -> list[dict]:
    return rows(url, "SELECT l.locktype, l.classid, l.objid, l.mode, l.relation::regclass::text AS rel FROM pg_locks l "
                     "WHERE l.granted AND l.pid = (SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND "
                     "classid = %s AND objid = %s AND mode = 'ExclusiveLock' AND granted "
                     "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))",
                datasets.LOCK_NAMESPACE, datasets.LOCK_KEY)


def _takes_no_domain_lock(url, locks) -> None:
    advisory = {(r["classid"], r["objid"], r["mode"]) for r in locks if r["locktype"] == "advisory"}
    # Only the dataset lock: exclusive, plus the shared mode a bind's own seeding-row trigger takes on the same key.
    assert advisory - {(datasets.LOCK_NAMESPACE, datasets.LOCK_KEY, "ShareLock")} == \
        {(datasets.LOCK_NAMESPACE, datasets.LOCK_KEY, "ExclusiveLock")}
    assert not [r for r in locks if r["locktype"] == "tuple"]
    for r in locks:
        if r["locktype"] == "relation" and not r["rel"].startswith(("dataset_", "pg_")):
            assert r["mode"] == "AccessShareLock", r           # plain reads only outside the dataset tables
    with psycopg.connect(url) as other:                       # and every domain lock is free for others
        other.execute("SET lock_timeout = '2s'")
        other.execute("SELECT identity_xact_lock('harbor', 'CUS-1001', 'po-1')")
        other.execute("SELECT pg_advisory_xact_lock(7720001, hashtext('harbor'))")   # the dispatch control lock
        other.execute("SELECT id FROM cases FOR UPDATE")
        other.execute("SELECT id FROM jobs FOR UPDATE")
        other.execute("SELECT id FROM submission_intents FOR UPDATE")


def test_the_exclusive_holder_takes_no_other_domain_lock(url, sb):
    binding = Held(lambda hook: bind(url, sb, hook=hook), "locked").wait()
    _takes_no_domain_lock(url, _holder_locks(url))
    assert binding.release()[0] == 201
    resetting = Held(lambda hook: reset(url, sb, hook=hook), "locked").wait()
    _takes_no_domain_lock(url, _holder_locks(url))
    assert resetting.release()[0] == 201


# --- intake against reset --------------------------------------------------------------------------------------------

def _intake(url, store, text, key=None, hook=None):
    return accept(url, store, actor=ACTOR, scope=OWNER, idempotency_key=key or f"in-{uuid.uuid4()}", channel="paste",
                  data=text.encode(), media_type=TEXT_MEDIA_TYPE, pages=None, filename=None,
                  declared_type="text/plain", request_id=f"req-{uuid.uuid4()}", hook=hook)


def _epoch_of(url, case_id) -> int:
    return rows(url, "SELECT dataset_epoch FROM cases WHERE id = %s", case_id)[0]["dataset_epoch"]


def test_race_intake_first_keeps_its_epoch_and_the_reset_waits_or_refuses_busy(bound, sb, store):
    text = f"PO 77\nIntake reference {uuid.uuid4()}\n"
    intake = Held(lambda hook: _intake(bound, store, text, hook=hook), "epoch_chosen").wait()
    refused("RESET_BUSY", reset, bound, sb, clock=fast_clock(), sleep=lambda _: None)
    resetting = threading.Thread(target=lambda: reset(bound, sb))
    resetting.start()                                         # spins on the try-lock; never queues
    time.sleep(0.2)
    assert rows(bound, "SELECT count(*) AS n FROM pg_locks WHERE NOT granted AND pid IN "
                       "(SELECT pid FROM pg_stat_activity WHERE datname = current_database())")[0]["n"] == 0
    case_id = intake.release().case_id
    resetting.join(30)
    assert _epoch_of(bound, case_id) == 1 and head(bound)["epoch"] == 2
    assert get_case(bound, case_id, OWNER)["dataset"] == {"epoch": 1, "status": "retired"}


def test_race_reset_first_makes_the_waiting_intake_choose_the_new_epoch(bound, sb, store):
    sb.answers = [UNKNOWN]                                    # the new epoch stays pending: intake is still allowed
    text = f"PO 78\nIntake reference {uuid.uuid4()}\n"
    first_key = f"in-{uuid.uuid4()}"
    old_case = _intake(bound, store, text, key=first_key).case_id
    resetting = Held(lambda hook: reset(bound, sb, hook=hook), "locked").wait()
    seen = []
    intake = threading.Thread(target=lambda: seen.append(_intake(bound, store, text)))
    intake.start()
    wait_for_waiter(bound)                                    # the intake waits on the shared dataset lock
    resetting.release()
    intake.join(30)
    new_case = seen[0]
    assert (new_case.replayed, new_case.repeat_of) == (False, None)   # same bytes, new epoch: a new case
    assert (_epoch_of(bound, old_case), _epoch_of(bound, new_case.case_id)) == (1, 2)
    assert get_case(bound, new_case.case_id, OWNER)["dataset"] == {"epoch": 2, "status": "pending"}
    replay = _intake(bound, store, text, key=first_key)       # replaying the old request returns the old case
    assert (replay.case_id, replay.replayed) == (old_case, True)
    again = _intake(bound, store, text)                       # a repeat within the new epoch finds the new case
    assert again.repeat_of == new_case.case_id


# --- database guards -------------------------------------------------------------------------------------------------

def _violates(url, constraint, sql, *args):
    with psycopg.connect(url) as conn, pytest.raises(psycopg.errors.IntegrityError) as err:
        conn.execute(sql, args)
    if constraint:
        assert err.value.diag.constraint_name == constraint, err.value
    return err.value


def _request_row(url, action="reset", scope=OWNER) -> int:
    with psycopg.connect(url) as conn:
        return conn.execute(
            "INSERT INTO dataset_requests (actor, client_request_id, action, fingerprint, scope, reason, target_event) "
            "VALUES ('dev:local', %s, %s, repeat('0', 64), %s, 'by hand', "
            "CASE WHEN %s = 'complete' THEN (SELECT max(id) FROM dataset_events) END) RETURNING id",
            (rid(), action, scope, action)).fetchone()[0]


def test_the_database_enforces_the_chain_shape_and_one_owner(url, sb):
    insert = ("INSERT INTO dataset_events (seq, kind, epoch, follows, follows_seq, follows_epoch, scope, sandbox_id, "
              "dataset, expect_current, observed_current, legacy_intents, request) "
              "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")
    with pytest.raises(psycopg.errors.CheckViolation):        # a root bind is epoch 1
        with psycopg.connect(url) as conn:
            conn.execute(insert, (1, "bind", 2, None, None, None, OWNER, "sb", "harbor-v1-x-1", None, "harbor-v1-x-1",
                                  0, _request_row(url, "bind")))
    assert bind(url, sb)[0] == 201
    root = head(url)
    with pytest.raises(psycopg.errors.CheckViolation):        # a bind is only ever the root
        with psycopg.connect(url) as conn:
            conn.execute(insert, (2, "bind", 2, root["id"], 1, 1, OWNER, TEST_SANDBOX_ID, "harbor-v1-x-2", None,
                                  "harbor-v1-x-2", 0, _request_row(url, "bind")))
    with pytest.raises(psycopg.errors.CheckViolation):        # predecessor + 1
        with psycopg.connect(url) as conn:
            conn.execute(insert, (2, "reset", 3, root["id"], 1, 1, OWNER, TEST_SANDBOX_ID, "harbor-v1-x-3", BOOT,
                                  BOOT, None, _request_row(url)))
    with pytest.raises(psycopg.errors.IntegrityError):        # no gap, no fork
        with psycopg.connect(url) as conn:
            conn.execute(insert, (3, "reset", 2, root["id"], 2, 1, OWNER, TEST_SANDBOX_ID, "harbor-v1-x-4", BOOT,
                                  BOOT, None, _request_row(url)))
    _violates(url, "dataset_events_one_owner", insert, 2, "reset", 2, root["id"], 1, 1, "other", TEST_SANDBOX_ID,
              "harbor-v1-x-5", BOOT, BOOT, None, _request_row(url, scope="other"))
    _violates(url, "dataset_events_one_owner", insert, 2, "reset", 2, root["id"], 1, 1, OWNER, "another-sandbox",
              "harbor-v1-x-6", BOOT, BOOT, None, _request_row(url))
    sb.answers = [UNKNOWN]
    assert reset(url, sb)[0] == 202
    pending = head(url)
    _violates(url, "dataset_events_one_pending", insert, 3, "reset", 3, pending["id"], 2, 2, OWNER, TEST_SANDBOX_ID,
              "harbor-v1-x-7", BOOT, BOOT, None, _request_row(url))
    _violates(url, "dataset_events_supersede_refuted",
              "INSERT INTO dataset_events (seq, kind, epoch, follows, follows_seq, follows_epoch, supersedes, scope, "
              "sandbox_id, dataset, expect_current, observed_current, request) "
              "VALUES (3, 'reset', 3, %s, 2, 2, %s, %s, %s, 'harbor-v1-x-8', %s, %s, %s)",
              pending["id"], pending["id"], OWNER, TEST_SANDBOX_ID, BOOT, BOOT, _request_row(url))


def test_the_database_guards_calls_answers_and_the_gate(bound, sb):
    sb.answers = [UNKNOWN]
    pending = reset(bound, sb)[1]["event"]
    _violates(bound, "dataset_seed_calls_stored_values",
              "INSERT INTO dataset_seed_calls (event_id, call_no, request, dataset, expect_current, owner) "
              "VALUES (%s, 2, %s, %s, 'harbor-v1-recomputed', 'harbor:harbor')",
              pending["id"], _request_row(bound, "complete"), pending["dataset"])
    _violates(bound, "dataset_seed_calls_stored_values",
              "INSERT INTO dataset_seed_calls (event_id, call_no, request, dataset, expect_current, owner) "
              "VALUES (%s, 1, %s, %s, %s, 'harbor:harbor')",
              head(bound)["id"] - 1, _request_row(bound, "complete"), BOOT, BOOT)   # the bind: not a reset
    [call] = rows(bound, "SELECT * FROM dataset_seed_calls WHERE event_id = %s", pending["id"])
    gate = ("INSERT INTO dataset_seedings (event_id, epoch, dataset, sandbox_id, answer_call, published_by) "
            "VALUES (%s, %s, %s, %s, %s, %s)")
    _violates(bound, "dataset_seedings_positive", gate, pending["id"], 2, pending["dataset"], TEST_SANDBOX_ID,
              call["id"], call["request"])                    # call 1 answered UNKNOWN
    with psycopg.connect(bound) as conn:
        conn.execute("INSERT INTO dataset_seed_answers (call_id, event_id, classification, http_status, sandbox_id, "
                     "current_dataset) VALUES (%s, %s, 'SEEDED', 201, %s, %s) ON CONFLICT DO NOTHING",
                     (call["id"], pending["id"], TEST_SANDBOX_ID, pending["dataset"]))
    assert answers(bound, pending["id"]) == ["UNKNOWN"]       # at most one answer per call: the first stays
    complete(bound, FakeSandbox(BOOT, answers=[stale]), pending["id"])
    complete_call = rows(bound, "SELECT id, request FROM dataset_seed_calls WHERE event_id = %s AND call_no = 2",
                         pending["id"])[0]
    with psycopg.connect(bound) as conn:                      # a positive answer on a third, hand-made call
        conn.execute("SET session_replication_role = replica")
        third = conn.execute("INSERT INTO dataset_seed_calls (event_id, call_no, request, dataset, expect_current, "
                             "owner) VALUES (%s, 3, %s, %s, %s, 'harbor:harbor') RETURNING id",
                             (pending["id"], _request_row(bound, "complete"), pending["dataset"], BOOT)).fetchone()[0]
        conn.execute("INSERT INTO dataset_seed_answers (call_id, event_id, classification, http_status, sandbox_id, "
                     "current_dataset) VALUES (%s, %s, 'SEEDED', 201, %s, %s)",
                     (third, pending["id"], TEST_SANDBOX_ID, pending["dataset"]))
    _violates(bound, "dataset_seedings_not_refuted", gate, pending["id"], 2, pending["dataset"], TEST_SANDBOX_ID,
              third, complete_call["request"])                # a STALE answer is on record: never a gate


def test_concurrent_completion_requests_take_one_call_number_each(bound, sb):
    """Two distinct completion requests for one pending reset: the second waits on the per-reset completion lock,
    then reads the budget and the call number after the first committed. No duplicate call number, no error."""
    sb.answers = [UNKNOWN, UNKNOWN, UNKNOWN]
    event = reset(bound, sb)[1]["event"]["id"]
    first = Held(lambda hook: complete(bound, sb, event, hook=hook), "completion_locked").wait()
    second = []
    thread = threading.Thread(target=lambda: second.append(complete(bound, sb, event)))
    thread.start()
    wait_for_waiter(bound)                         # the second request queues behind the first
    assert first.release()[0] == 202
    thread.join(30)
    assert second[0][0] == 202
    assert [c["call_no"] for c in rows(bound, "SELECT call_no FROM dataset_seed_calls WHERE event_id = %s "
                                               "ORDER BY call_no", event)] == [1, 2, 3]


def test_a_completion_whose_gate_another_request_published_stays_replayable(bound, sb):
    """A completion commits its request, then another request publishes the gate first. The first owns neither a
    call nor the seeding row; its exact retry still finds its reset (stored with the request) and replays."""
    class Stop(Exception):
        pass

    def stop(point):
        if point == "recorded_answer":
            raise Stop

    with pytest.raises(Stop):
        reset(bound, sb, hook=stop)                # SEEDED is recorded; the gate is not yet published
    with connect(bound) as conn:
        event = datasets.head(conn)["id"]
    original = Held(lambda hook: complete(bound, sb, event, request="completion-original", hook=hook),
                    "publishing").wait()           # holding the shared lock, before its gate check
    assert complete(bound, sb, event, request="completion-other")[0] == 201   # this one publishes
    status, out = original.release()
    assert (status, out["event"]["status"], out["call"]) == (201, "open", None)
    status, out = complete(bound, sb, event, request="completion-original")
    assert (status, out["outcome"], out["event"]["status"]) == (200, "replayed", "open")
    assert len(sb.calls) == 1                      # neither completion called the sandbox
    [req] = rows(bound, "SELECT target_event FROM dataset_requests WHERE client_request_id = %s",
                 "completion-original")
    assert req["target_event"] == event


def test_an_open_reset_takes_no_more_calls(bound, sb):
    opened = reset(bound, sb)[1]["event"]
    _violates(bound, "dataset_seed_calls_pending_head",
              "INSERT INTO dataset_seed_calls (event_id, call_no, request, dataset, expect_current, owner) "
              "VALUES (%s, 2, %s, %s, %s, 'harbor:harbor')",
              opened["id"], _request_row(bound, "complete"), opened["dataset"], opened["expect_current"])
    refused("NOT_PENDING", complete, bound, sb, opened["id"])


@pytest.mark.parametrize("table", ["dataset_requests", "dataset_events", "dataset_seed_calls", "dataset_seed_answers",
                                   "dataset_seedings"])
def test_the_dataset_tables_are_append_only(bound, sb, table):
    sb.answers = [UNKNOWN]
    reset(bound, sb)
    with psycopg.connect(bound) as conn, pytest.raises(psycopg.Error):
        conn.execute(f"DELETE FROM {table}")
    with psycopg.connect(bound) as conn, pytest.raises(psycopg.Error):
        conn.execute(f"UPDATE {table} SET created_at = now()")
    with psycopg.connect(bound) as conn, pytest.raises(psycopg.Error):
        conn.execute(f"TRUNCATE {table} CASCADE")


def _case(url, epoch=None) -> uuid.UUID:
    case_id = uuid.uuid4()
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO cases (id, channel, submitted_by, scope, dataset_epoch) "
                     "VALUES (%s, 'paste', 'dev:local', 'harbor', %s)", (case_id, epoch))
    return case_id


def test_epochs_are_stamped_once_and_relationships_never_cross_them(bound, sb):
    old = _case(bound)
    assert _epoch_of(bound, old) == 1
    reset(bound, sb)
    new = _case(bound)
    assert _epoch_of(bound, new) == 2
    _violates(bound, "cases_current_epoch", "INSERT INTO cases (id, channel, submitted_by, scope, dataset_epoch) "
              "VALUES (%s, 'paste', 'dev:local', 'harbor', 1)", uuid.uuid4())
    _violates(bound, "cases_epoch_immutable", "UPDATE cases SET dataset_epoch = 2 WHERE id = %s", old)
    _violates(bound, "jobs_case_epoch", "INSERT INTO jobs (case_id, kind, dataset_epoch) VALUES (%s, 'extract', 2)",
              old)
    with psycopg.connect(bound) as conn:
        job = conn.execute("INSERT INTO jobs (case_id, kind) VALUES (%s, 'extract') RETURNING dataset_epoch",
                           (old,)).fetchone()[0]
    assert job == 1                                           # a job takes its case's epoch
    _violates(bound, "jobs_epoch_immutable", "UPDATE jobs SET dataset_epoch = 2 WHERE case_id = %s", old)
    _violates(bound, "case_links_same_epoch", "INSERT INTO case_links (case_id, logical_case_id, kind, detail, "
              "created_by) VALUES (%s, %s, 'possible_amendment', '{}', 'dev:local')", new, old)
    _violates(bound, "case_link_decisions_same_epoch",
              "INSERT INTO case_link_decisions (link_id, case_revision_id, logical_revision_id, decision, actor, "
              "reason, evidence, case_id, logical_case_id, scope, client_request_id, fingerprint) "
              "VALUES (1, 1, 1, 'dismiss_amendment', 'dev:local', 'r', '[]', %s, %s, 'harbor', 'c', repeat('0', 64))",
              new, old)
    _violates(bound, "case_inherited_sources_same_epoch",
              "INSERT INTO case_inherited_sources (case_id, source_case_id, decision_id, revision_id, position, "
              "artifact_sha256, parser_version, segments) VALUES (%s, %s, 1, 1, 1, repeat('0', 64), 'p', '{}')",
              new, old)
    _violates(bound, "case_identities_same_epoch",
              "INSERT INTO case_identities (case_id, scope, role, logical_case_id) VALUES (%s, 'harbor', 'linked', %s)",
              new, old)


def test_fence_holds_match_their_job_and_the_retiring_event(bound, sb):
    _violates(bound, None, "INSERT INTO dataset_fence_holds (job_id, fencing_token, intent_id, case_id, scope, "
              "dataset_epoch, event_id, disposition, intent_status) "
              "VALUES (1, 1, %s, %s, 'harbor', 1, 1, 'held', 'pending')", uuid.uuid4(), uuid.uuid4())


def test_only_a_completion_names_a_target_reset_and_it_must_exist(bound):
    insert = ("INSERT INTO dataset_requests (actor, client_request_id, action, fingerprint, scope, reason, "
              "target_event) VALUES ('dev:local', %s, %s, repeat('0', 64), %s, 'by hand', %s)")
    for action, target in (("complete", None), ("reset", head(bound)["id"]), ("bind", head(bound)["id"])):
        with psycopg.connect(bound) as conn, pytest.raises(psycopg.errors.CheckViolation) as err:
            conn.execute(insert, (rid(), action, OWNER, target))
        assert err.value.diag.constraint_name == "dataset_requests_target"
    with psycopg.connect(bound) as conn, pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(insert, (rid(), "complete", OWNER, 10**9))


@pytest.mark.parametrize("other", ["completion", "reset_retry"])
def test_two_publishers_racing_for_one_gate_both_succeed_and_one_gate_exists(bound, sb, other):
    """A recorded SEEDED answer, and two publishers that both pass every gate check before either inserts: a
    completion and another completion, or a completion and an exact retry of the reset request. One insert wins, the
    other finds its row; both report the epoch open, and neither calls the sandbox again."""
    class Stop(Exception):
        pass

    def stop(point):
        if point == "recorded_answer":
            raise Stop

    with pytest.raises(Stop):
        reset(bound, sb, request="reset-under-race", hook=stop)
    event = head(bound)["id"]
    calls = len(sb.calls)
    first = Held(lambda hook: complete(bound, sb, event, request="publisher-1", hook=hook), "gate_checked").wait()
    if other == "completion":
        second = Held(lambda hook: complete(bound, sb, event, request="publisher-2", hook=hook), "gate_checked")
    else:
        second = Held(lambda hook: reset(bound, sb, request="reset-under-race", hook=hook), "gate_checked")
    second.wait()                                   # both read "no gate" and hold before inserting
    out = [first.release(), second.release()]
    assert [o[1]["event"]["status"] for o in out] == ["open", "open"]
    assert out[0][0] == 201 and out[1][0] == (201 if other == "completion" else 200)
    assert len(rows(bound, "SELECT * FROM dataset_seedings WHERE event_id = %s", event)) == 1
    assert len(sb.calls) == calls
