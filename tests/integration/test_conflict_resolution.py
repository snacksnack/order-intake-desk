"""Resolving submission conflicts from evidence (RC1-777, ADR 0028) against real Postgres, S3 and the sandbox ERP.

The contradictions are built on purpose: the real sandbox commits worker A's order while a scripted answer tells
worker B something else about the same key. The normal sandbox contract never answers both for one key.

What is under test: a conflict resolves only to "created", only from a fresh verified lookup, only for the PO's single
live intent; verification never POSTs and stays within one budget per episode; a resolution never reopens, resumes or
releases anything; a contradiction arriving later is a new conflict. Every "one order" is read from the destination's
own tables.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import conflict_verify as cv
from harbor import retry_policy as policy
from harbor import submit_worker
from harbor.api.app import create_app
from harbor.approval import _submission_conflict
from harbor.db import connect
from harbor.states import transition
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_approval import approver_settings, body_from, case, client, preview  # noqa: F401
from tests.integration.test_dispatch_pause import app_for, pause, unpause
from tests.integration.test_sandbox_erp import API, admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (  # noqa: F401
    EARLY,
    NOT_FOUND,
    REJECTION,
    Paused,
    Scripted,
    admin_client,
    exactly_one_order,
    fresh,
    go,
)
from tests.integration.test_submit_worker import (  # noqa: F401
    approve,
    conflicts,
    destination,
    erp,
    expire_lease,
    fault,
    fresh_dataset,
    intent_of,
    lookups,
    receipt_for,
    state,
)
from tests.integration.test_timeline import entries, of
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)

REASON = "Fresh lookup shows the order exists"


# --- helpers ---------------------------------------------------------------------------------------------------------

class NoPost(Scripted):
    """The real sandbox for lookups (or scripted answers); any POST fails the test."""

    def send_order(self, body, key):
        raise AssertionError("verification must never POST")


def rid() -> str:
    return f"cr-{uuid.uuid4()}"


def verify(c, intent, reason="Need fresh evidence", request_id=None):
    return c.post(f"/api/submissions/{intent['id']}/conflicts/verify",
                  json={"reason": reason, "client_request_id": request_id or rid()})


def renew(c, intent, reason="Window closed; look again", request_id=None):
    return c.post(f"/api/submissions/{intent['id']}/conflicts/verify/renew",
                  json={"reason": reason, "client_request_id": request_id or rid()})


def resolve(c, intent, ids, reason=REASON, request_id=None):
    return c.post(f"/api/submissions/{intent['id']}/conflicts/resolve",
                  json={"reason": reason, "client_request_id": request_id or rid(), "conflict_ids": ids})


def view(c, intent) -> dict:
    r = c.get(f"/api/submissions/{intent['id']}/conflicts")
    assert r.status_code == 200, r.text
    return r.json()


def open_ids(c, intent) -> list[int]:
    return [x["id"] for x in view(c, intent)["open_conflicts"]]


def run_verify(settings, adapter, hook=submit_worker._noop, env=submit_worker.DEFAULT_ENV):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        return cv.work_one(conn, adapter, hook, env)


def verify_due(settings, case_id) -> None:
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET not_before = now() WHERE case_id = %s AND kind = 'conflict_verify' "
                     "AND state = 'retry_scheduled'", (case_id,))


def expire_verify(settings, case_id) -> None:
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET lease_until = now() - interval '1 second' WHERE case_id = %s "
                     "AND kind = 'conflict_verify'", (case_id,))


def verify_job(settings, case_id) -> dict:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM jobs WHERE case_id = %s AND kind = 'conflict_verify' ORDER BY id DESC "
                            "LIMIT 1", (case_id,)).fetchone()


def rows(settings, sql, *args) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchall()


def n(settings, sql, *args) -> int:
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchone()[0]


def resolutions(settings, intent) -> list[dict]:
    return rows(settings, "SELECT * FROM submission_conflict_resolutions WHERE intent_id = %s ORDER BY id",
                intent["id"])


def roles(settings, resolution_id) -> set[tuple]:
    return {("attempt", r["attempt_id"], r["role"]) if r["attempt_id"] else ("lookup", r["lookup_id"], r["role"])
            for r in rows(settings, "SELECT * FROM submission_resolution_evidence WHERE resolution_id = %s",
                          resolution_id)}


def writes(settings, case_id) -> dict:
    """Everything a refused request must leave alone."""
    return {"resolutions": n(settings, "SELECT count(*) FROM submission_conflict_resolutions WHERE case_id = %s",
                             case_id),
            "episodes": n(settings, "SELECT count(*) FROM conflict_verify_episodes WHERE case_id = %s", case_id),
            "events": n(settings, "SELECT count(*) FROM case_events WHERE case_id = %s", case_id),
            "requests": n(settings, "SELECT count(*) FROM conflict_requests r JOIN submission_intents i "
                                    "ON i.id = r.intent_id WHERE i.case_id = %s", case_id),
            "case": state(settings, case_id)["case"], "intent": state(settings, case_id)["intent"]}


class VPaused:
    """A verification worker in a thread that stops at a hook point until released."""

    def __init__(self, settings, adapter, point):
        self.reached, self.gate, self.results = threading.Event(), threading.Event(), []

        def hook(p):
            if p == point:
                self.reached.set()
                assert self.gate.wait(60)

        self.thread = threading.Thread(target=lambda: self.results.append(run_verify(settings, adapter, hook)))
        self.thread.start()
        assert self.reached.wait(60)

    def release(self):
        self.gate.set()
        self.thread.join(60)
        return self.results[0]


def wait_for_lock_waiter(settings, timeout=20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if n(settings, "SELECT count(*) FROM pg_locks WHERE NOT granted"):
            return
        time.sleep(0.02)
    raise AssertionError("nobody waited on a lock")


# --- scenarios -------------------------------------------------------------------------------------------------------

def held_conflict(client, settings, sandbox, erp, case_id) -> dict:
    """CREATED_AND_REJECTED on a live intent: A's real order committed; B was told the same key was rejected. The
    case is held, the intent outcome_unknown, the PO reserved."""
    intent = approve(client, settings, case_id, erp)
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case_id)
    b = Paused(settings, Scripted(sandbox, sends=[REJECTION], lookups=[NOT_FOUND]), "sent")
    assert a.release().action == "stale"
    assert b.release().detail == {"reason": "RECEIPT_CONFLICT", "codes": ["CREATED_AND_REJECTED"]}
    return intent


def ids_differ(client, settings, sandbox, erp, case_id, *, other_verifies: bool) -> dict:
    """B is told the same key created another order. Its receipt verifies, or (subtotal changed) it does not."""
    intent = approve(client, settings, case_id, erp)
    other = {**receipt_for(intent), "order_id": "SO-OTHER-1"}
    if not other_verifies:
        other["subtotal"] = "0.01"
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case_id)
    b = Paused(settings, Scripted(sandbox, sends=[(201, json.dumps(other).encode())], lookups=[NOT_FOUND]), "sent")
    assert a.release().action == "stale"
    r = b.release()
    assert r.detail["reason"] == "RECEIPT_CONFLICT" and "ORDER_IDS_DIFFER" in r.detail["codes"]
    return intent


def confirmed_conflict(client, settings, sandbox, erp, http, case_id) -> dict:
    """RECEIPTS_DISAGREE after confirmation: B's lookup confirmed the order; A's wrong receipt arrived late."""
    intent = approve(client, settings, case_id, erp)
    fault(http, intent, "mismatched_receipt", mutation="subtotal")
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case_id)
    assert go(settings, erp).action == "submitted"
    assert a.release().action == "stale"
    assert [c["codes"] for c in conflicts(settings, case_id)] == [["RECEIPTS_DISAGREE"]]
    return intent


def proven(admin_client, settings, sandbox, intent, case_id) -> int:
    """Open verification and run one lookup-only claim against the real sandbox: it finds the order."""
    assert verify(admin_client, intent).status_code == 201
    r = run_verify(settings, NoPost(sandbox))
    assert (r.action, r.detail["reason"]) == ("done", cv.PROOF_FOUND)
    return r.detail["lookup_id"]


# --- the proof matrix ------------------------------------------------------------------------------------------------

def test_created_and_rejected_resolves_from_a_fresh_verified_lookup_without_any_post(client, admin_client, settings,
                                                                                     sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    before = state(settings, case)
    [c] = conflicts(settings, case)
    proof = proven(admin_client, settings, sandbox, intent, case)
    ev = view(admin_client, intent)["evaluation"]
    assert (ev["outcome"], ev["codes"], ev["proof_lookup_id"], ev["edge"]) == ("created", [], proof, "confirm")

    r = resolve(admin_client, intent, [c["id"]])
    assert r.status_code == 201, r.text
    out = r.json()
    assert (out["outcome"], out["intent_status"], out["case_status"]) == ("created", "confirmed", "submitted")
    s = state(settings, case)
    assert (s["case"], s["intent"], s["job"]["state"]) == ("submitted", "confirmed", "done")
    assert intent_of(settings, case)["confirmed_lookup_id"] == proof
    # Every answer is kept unchanged; each has a role. The rejection is set aside, not deleted.
    assert s["outcomes"] == before["outcomes"] and s["attempts"] == before["attempts"]
    created, rejected = [o["attempt_id"] for o in s["outcomes"] if o["classification"] == "CREATED"], \
        [o["attempt_id"] for o in s["outcomes"] if o["classification"] == "REJECTED"]
    [res] = resolutions(settings, intent)
    assert roles(settings, res["id"]) == {("lookup", proof, "proof"), ("attempt", created[0], "corroborates"),
                                          ("attempt", rejected[0], "set_aside")}
    assert (res["actor"], res["reason"], res["outcome"], res["edge"]) == ("dev:local", REASON, "created", "confirm")
    assert view(admin_client, intent)["open_conflicts"] == []
    assert s["events"][-1][:2] == ("submission_hold", "submitted")
    assert s["events"][-1][3]["resolution_id"] == res["id"]
    # A resolved conflict still bars a new approval of this PO: an order exists for it.
    with connect(settings.database_url) as conn:
        assert _submission_conflict(conn, intent)["id"] == c["id"]
    exactly_one_order(sandbox, intent, posts=1)


def test_without_a_fresh_lookup_nothing_resolves_even_with_a_verified_receipt_on_record(client, admin_client, settings,
                                                                                         sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    before = writes(settings, case)
    r = resolve(admin_client, intent, [c["id"]])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "UNRESOLVED")
    assert r.json()["error"]["codes"] == ["NO_FRESH_PROOF"]
    assert writes(settings, case) == before


def test_lookups_that_find_nothing_prove_nothing_and_back_off(client, admin_client, settings, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    assert verify(admin_client, intent).status_code == 201
    waits = []
    for _ in range(3):
        verify_due(settings, case)
        r = run_verify(settings, NoPost(sandbox, lookups=[NOT_FOUND]), env=EARLY)
        assert r.action == "retry_scheduled"
        waits.append(round(n(settings, "SELECT extract(epoch FROM not_before - now()) FROM jobs WHERE id = %s",
                             verify_job(settings, case)["id"])))
    assert waits == [5, 10, 20]                       # 5 s x 2^(n-1), never polling faster
    r = resolve(admin_client, intent, [c["id"]])
    assert (r.status_code, r.json()["error"]["codes"]) == (409, ["NO_FRESH_PROOF"])
    assert state(settings, case)["case"] == "submission_hold"
    exactly_one_order(sandbox, intent, posts=1)


def test_receipts_disagree_after_confirmation_is_adjudicated_without_a_state_change(client, admin_client, settings,
                                                                                    sandbox, erp, http, case):
    intent = confirmed_conflict(client, settings, sandbox, erp, http, case)
    before = state(settings, case)
    confirmed = intent_of(settings, case)["confirmed_lookup_id"]
    [c] = conflicts(settings, case)
    proof = proven(admin_client, settings, sandbox, intent, case)
    r = resolve(admin_client, intent, [c["id"]])
    assert r.status_code == 201, r.text
    assert (r.json()["resolution"]["edge"], r.json()["case_status"]) == ("adjudicate", "submitted")
    after = state(settings, case)
    assert after["events"] == before["events"]                         # no case transition
    assert intent_of(settings, case)["confirmed_lookup_id"] == confirmed   # the original confirmation stands
    [res] = resolutions(settings, intent)
    unverified = [o["attempt_id"] for o in after["outcomes"] if not o["verified"]]
    assert roles(settings, res["id"]) == {("lookup", proof, "proof"), ("lookup", confirmed, "corroborates"),
                                          ("attempt", unverified[0], "set_aside")}
    exactly_one_order(sandbox, intent, posts=1)


def test_order_ids_differ_settles_when_the_other_id_does_not_verify(client, admin_client, settings, sandbox, erp,
                                                                    case):
    """ADR 0012: one order per dataset and external reference. A fresh verified lookup of O for the exact command
    leaves no room for another order under that reference; the unverified answer naming P is set aside as not the
    order for this reference, not recorded as nonexistent."""
    intent = ids_differ(client, settings, sandbox, erp, case, other_verifies=False)
    [c] = conflicts(settings, case)
    assert set(c["codes"]) == {"ORDER_IDS_DIFFER", "RECEIPTS_DISAGREE"}
    proof = proven(admin_client, settings, sandbox, intent, case)
    r = resolve(admin_client, intent, [c["id"]])
    assert r.status_code == 201, r.text
    s = state(settings, case)
    other = [o for o in s["outcomes"] if o["order_id"] == "SO-OTHER-1"]
    real = [o for o in s["outcomes"] if o["verified"]]
    [res] = resolutions(settings, intent)
    assert roles(settings, res["id"]) == {("lookup", proof, "proof"), ("attempt", real[0]["attempt_id"],
                                                                       "corroborates"),
                                          ("attempt", other[0]["attempt_id"], "set_aside")}
    assert res["order_id"] == real[0]["order_id"] != "SO-OTHER-1"
    assert s["case"] == "submitted"
    exactly_one_order(sandbox, intent, posts=1)


def test_two_verified_receipts_of_different_orders_stay_unresolved(client, admin_client, settings, sandbox, erp,
                                                                   case):
    intent = ids_differ(client, settings, sandbox, erp, case, other_verifies=True)
    [c] = conflicts(settings, case)
    assert c["codes"] == ["ORDER_IDS_DIFFER"]
    proven(admin_client, settings, sandbox, intent, case)        # corroborates one side: adds no conflict
    assert len(conflicts(settings, case)) == 1
    before = writes(settings, case)
    r = resolve(admin_client, intent, [c["id"]])
    assert (r.status_code, r.json()["error"]["codes"]) == (409, ["VERIFIED_ORDER_IDS_DIFFER"])
    assert writes(settings, case) == before
    # The database refuses the shortcut too: a verified receipt of another order cannot be set aside.
    other = [o for o in state(settings, case)["outcomes"] if o["order_id"] == "SO-OTHER-1"][0]
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation,
                                                                       match="cannot have role"):
        proof = lookups(settings, case)[-1]["id"]
        res = conn.execute(
            "INSERT INTO submission_conflict_resolutions (scope, customer_id, po_normalized, intent_id, case_id, "
            "outcome, proof_lookup_id, order_id, edge, intent_from, case_from, case_to, actor, reason, "
            "client_request_id) SELECT scope, customer_id, po_normalized, id, case_id, 'created', %s, "
            "(SELECT order_id FROM submission_lookup_outcomes WHERE lookup_id = %s), 'confirm', status, "
            "'submission_hold', 'submitted', 'dev:local', 'shortcut', 'cr-shortcut-1' FROM submission_intents "
            "WHERE id = %s RETURNING id", (proof, proof, intent["id"])).fetchone()[0]
        conn.execute("INSERT INTO submission_resolution_evidence (resolution_id, intent_id, attempt_id, role) "
                     "VALUES (%s, %s, %s, 'set_aside')", (res, intent["id"], other["attempt_id"]))


def test_a_rejected_and_reopened_target_stays_unresolved_and_its_reopening_is_untouched(client, admin_client, settings,
                                                                                        sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case)
    assert go(settings, Scripted(sandbox, sends=[REJECTION], lookups=[NOT_FOUND])).action == "rejected"
    assert a.release().action == "stale"               # the created answer lands after the reopening
    [c] = conflicts(settings, case)
    proven(admin_client, settings, sandbox, intent, case)
    reopenings = rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s", case)
    before = writes(settings, case)
    r = resolve(admin_client, intent, [c["id"]])
    assert (r.status_code, r.json()["error"]["codes"]) == (409, ["REJECTED_TARGET_NOT_SUPPORTED"])
    assert writes(settings, case) == before
    assert (before["case"], before["intent"]) == ("draft_ready", "rejected_no_create")
    assert rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s", case) == reopenings


# --- requests: replays, races, stale views ---------------------------------------------------------------------------

def test_an_exact_retry_replays_and_a_changed_request_under_the_same_id_is_refused(client, admin_client, settings,
                                                                                    sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    v = rid()
    first = verify(admin_client, intent, request_id=v)
    again = verify(admin_client, intent, request_id=v)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["replayed"] and again.json()["verification"] == first.json()["verification"]
    other = verify(admin_client, intent, reason="A different reason", request_id=v)
    assert (other.status_code, other.json()["error"]["code"]) == (409, "REQUEST_ID_REUSED")
    assert run_verify(settings, NoPost(sandbox)).detail["reason"] == cv.PROOF_FOUND

    q = rid()
    one = resolve(admin_client, intent, [c["id"]], request_id=q)
    two = resolve(admin_client, intent, [c["id"]], request_id=q)
    assert (one.status_code, two.status_code) == (201, 200)
    assert two.json()["replayed"] and two.json()["resolution"] == one.json()["resolution"]
    changed = resolve(admin_client, intent, [c["id"]], reason="Another reason", request_id=q)
    assert (changed.status_code, changed.json()["error"]["code"]) == (409, "REQUEST_ID_REUSED")
    assert len(resolutions(settings, intent)) == 1


def test_concurrent_resolutions_record_one(client, admin_client, settings, store, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    proven(admin_client, settings, sandbox, intent, case)
    clients = [app_for(settings, store, "administrator") for _ in range(4)]
    same = rid()
    ids = [rid(), rid(), same, same]
    with ThreadPoolExecutor(4) as pool:
        out = list(pool.map(lambda i: resolve(clients[i], intent, [c["id"]], request_id=ids[i]), range(4)))
    codes = sorted(r.status_code for r in out)
    assert codes == [200, 200, 200, 201], [r.text for r in out]
    assert {r.json()["resolution"]["id"] for r in out} == {resolutions(settings, intent)[0]["id"]}
    assert len(resolutions(settings, intent)) == 1
    assert {r.json()["outcome"] for r in out if r.status_code == 200} <= {"already_resolved", "created"}
    exactly_one_order(sandbox, intent, posts=1)


def test_a_stale_view_of_the_conflicts_is_refused_and_writes_nothing(client, admin_client, settings, sandbox, erp,
                                                                     case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    proven(admin_client, settings, sandbox, intent, case)
    before = writes(settings, case)
    r = resolve(admin_client, intent, [c["id"], c["id"] + 100000])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "EVIDENCE_CHANGED")
    assert r.json()["error"]["open_conflict_ids"] == [c["id"]]
    assert writes(settings, case) == before


def test_late_contradictory_evidence_waits_for_a_resolution_then_opens_a_new_conflict(client, settings, store,
                                                                                      sandbox, erp, case):
    """Resolution first: a stale verification answer (a receipt that does not verify) is held back by the
    resolution's locks, lands after it commits, and is a new conflict that blocks the PO again."""
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    admin = app_for(settings, store, "administrator")
    assert verify(admin, intent).status_code == 201
    bad = {**receipt_for(intent), "subtotal": "0.01"}
    late = VPaused(settings, NoPost(sandbox, lookups=[(200, json.dumps(bad).encode())]), "looked_up")
    expire_verify(settings, case)
    assert run_verify(settings, NoPost(sandbox)).detail["reason"] == cv.PROOF_FOUND

    reached, gate = threading.Event(), threading.Event()

    def hook(point):
        if point == "evaluated":
            reached.set()
            assert gate.wait(30)

    held = TestClient(create_app(dataclasses.replace(settings, dev_roles=("administrator",)), store, hook=hook),
                      headers=SAME_ORIGIN)
    out = []
    t = threading.Thread(target=lambda: out.append(resolve(held, intent, [c["id"]])))
    t.start()
    assert reached.wait(30)
    landed = threading.Thread(target=lambda: out.append(late.release()))
    landed.start()
    wait_for_lock_waiter(settings)                      # the late answer waits for the resolution's locks
    gate.set()
    t.join(30)
    landed.join(30)
    assert out[0].status_code == 201 and out[1].action == "stale"
    new = conflicts(settings, case)[-1]
    assert new["id"] != c["id"] and new["trigger_ref"].startswith("lookup:") and new["intent_status"] == "confirmed"
    assert new["codes"] == ["ORDER_IDS_DIFFER", "RECEIPTS_DISAGREE"]   # the scripted receipt names SO-900001
    assert open_ids(admin, intent) == [new["id"]]
    s = state(settings, case)
    assert (s["case"], s["intent"]) == ("submitted", "confirmed")        # terminal stays terminal
    # Blocks unsafe follow-ons: no dispatch under any key, no new approval of the PO.
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO submission_attempts (intent_id, attempt_no, job_id, fencing_token, "
                     "idempotency_key, command_sha256, body_sha256) SELECT id, 99, (SELECT id FROM jobs WHERE "
                     "intent_id = %s AND kind = 'submit'), 999, idempotency_key, command_sha256, command_sha256 "
                     "FROM submission_intents WHERE id = %s", (intent["id"], intent["id"]))
    with connect(settings.database_url) as conn:
        assert _submission_conflict(conn, intent) is not None
    # A new verification opens a new episode: the resolved one is closed.
    r = verify(admin, intent)
    assert r.status_code == 201 and r.json()["verification"]["seq"] == 2
    exactly_one_order(sandbox, intent, posts=1)


def test_evidence_landing_first_changes_the_conflict_set_and_the_old_view_is_refused(client, admin_client, settings,
                                                                                    sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    assert verify(admin_client, intent).status_code == 201
    bad = {**receipt_for(intent), "subtotal": "0.01"}
    late = VPaused(settings, NoPost(sandbox, lookups=[(200, json.dumps(bad).encode())]), "looked_up")
    expire_verify(settings, case)
    assert run_verify(settings, NoPost(sandbox)).detail["reason"] == cv.PROOF_FOUND
    assert late.release().action == "stale"            # its contradiction is recorded first
    assert len(conflicts(settings, case)) == 2
    r = resolve(admin_client, intent, [c["id"]])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "EVIDENCE_CHANGED")
    # Reviewing the new set: the newest conflict is later than the proof, so a fresh lookup is needed again.
    r = resolve(admin_client, intent, open_ids(admin_client, intent))
    assert (r.status_code, r.json()["error"]["codes"]) == (409, ["NO_FRESH_PROOF"])


def test_a_corroborating_late_answer_and_recomputing_the_old_evidence_do_not_reopen(client, admin_client, settings,
                                                                                    sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    assert verify(admin_client, intent).status_code == 201
    late = VPaused(settings, NoPost(sandbox), "looked_up")       # a real, verified answer of the same order
    expire_verify(settings, case)
    assert run_verify(settings, NoPost(sandbox)).detail["reason"] == cv.PROOF_FOUND
    assert resolve(admin_client, intent, [c["id"]]).status_code == 201
    assert late.release().action == "stale"
    assert len(conflicts(settings, case)) == 1 and open_ids(admin_client, intent) == []
    with connect(settings.database_url) as conn, conn.transaction():
        submit_worker._lock_intent(conn, str(intent["id"]))
        assert submit_worker.verdict(conn, str(intent["id"])).kind == "confirm"   # the set-aside rejection is out


def test_an_approval_racing_a_resolution_creates_nothing(approver_settings, client, settings, store, sandbox, erp,
                                                        case):
    """The approval waits on the case row the resolution holds, then sees a submitted case and its intent: no new
    approval, intent or job."""
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    admin = app_for(settings, store, "administrator")
    proven(admin, settings, sandbox, intent, case)
    body = body_from(preview(client, case))
    counts = (n(settings, "SELECT count(*) FROM approvals WHERE case_id = %s", case),
              n(settings, "SELECT count(*) FROM submission_intents WHERE case_id = %s", case),
              n(settings, "SELECT count(*) FROM jobs WHERE case_id = %s AND kind = 'submit'", case))
    reached, gate = threading.Event(), threading.Event()

    def hook(point):
        if point == "evaluated":
            reached.set()
            assert gate.wait(30)

    held = TestClient(create_app(dataclasses.replace(settings, dev_roles=("administrator",)), store, hook=hook),
                      headers=SAME_ORIGIN)
    out = []
    t = threading.Thread(target=lambda: out.append(resolve(held, intent, [c["id"]])))
    t.start()
    assert reached.wait(30)
    approver = TestClient(create_app(approver_settings, store), headers=SAME_ORIGIN)
    t2 = threading.Thread(target=lambda: out.append(approver.post(f"/api/cases/{case}/approve", json=body)))
    t2.start()
    wait_for_lock_waiter(settings)
    gate.set()
    t.join(30)
    t2.join(30)
    assert out[0].status_code == 201
    assert out[1].status_code in (200, 409), out[1].text
    assert (n(settings, "SELECT count(*) FROM approvals WHERE case_id = %s", case),
            n(settings, "SELECT count(*) FROM submission_intents WHERE case_id = %s", case),
            n(settings, "SELECT count(*) FROM jobs WHERE case_id = %s AND kind = 'submit'", case)) == counts
    assert state(settings, case)["case"] == "submitted"
    exactly_one_order(sandbox, intent, posts=1)


# --- boundaries: no reopen, no resume, no pause change ---------------------------------------------------------------

def test_while_paused_verification_and_resolution_run_and_change_no_pause_record(client, admin_client, settings, store,
                                                                                sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    assert pause(admin_client).status_code == 201
    try:
        ctl = n(settings, "SELECT count(*) FROM dispatch_control_events")
        holds = n(settings, "SELECT count(*) FROM dispatch_pause_holds")
        attempts = n(settings, "SELECT count(*) FROM submission_attempts WHERE intent_id = %s", intent["id"])
        proven(admin_client, settings, sandbox, intent, case)
        assert resolve(admin_client, intent, [c["id"]]).status_code == 201
        assert n(settings, "SELECT count(*) FROM dispatch_control_events") == ctl
        assert n(settings, "SELECT count(*) FROM dispatch_pause_holds") == holds
        assert n(settings, "SELECT count(*) FROM submission_attempts WHERE intent_id = %s", intent["id"]) == attempts
        assert admin_client.get("/api/admin/dispatch").json()["paused"] is True    # still paused
    finally:
        assert unpause(admin_client).status_code == 201
    exactly_one_order(sandbox, intent, posts=1)


def test_resolution_never_resumes_a_hold_for_dispatch_and_ordinary_resume_still_refuses(client, admin_client,
                                                                                         settings, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    r = admin_client.post(f"/api/submissions/{intent['id']}/resume",
                          json={"reason": "try again", "client_request_id": rid()})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "NOT_RESUMABLE")
    [c] = conflicts(settings, case)
    proven(admin_client, settings, sandbox, intent, case)
    assert resolve(admin_client, intent, [c["id"]]).status_code == 201
    assert n(settings, "SELECT count(*) FROM submission_resumes WHERE intent_id = %s", intent["id"]) == 0
    assert go(settings, NoPost(sandbox)) is None       # nothing claimable: the submit job is done, not queued
    exactly_one_order(sandbox, intent, posts=1)


# --- the verification budget -----------------------------------------------------------------------------------------

def test_nine_lookups_then_exhausted_shared_by_actors_and_request_ids(client, admin_client, settings, store, sandbox,
                                                                      erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    assert verify(admin_client, intent).status_code == 201
    other = app_for(settings, store, "administrator")
    for i in range(policy.MAX_LOOKUPS):
        verify_due(settings, case)
        r = run_verify(settings, NoPost(sandbox, lookups=[NOT_FOUND]), env=EARLY)
        assert r.action == ("retry_scheduled" if i < policy.MAX_LOOKUPS - 1 else "exhausted"), (i, r)
        joined = verify(other if i % 2 else admin_client, intent)      # another request id, another actor: joins
        assert joined.status_code == 200 and joined.json()["verification"]["episode_id"] == \
            view(admin_client, intent)["verification"]["episode_id"]
    v = view(admin_client, intent)["verification"]
    assert (v["job_state"], v["hold_reason"], v["lookups_used"]) == ("exhausted", cv.EXHAUSTED, 9)
    assert verify(admin_client, intent).json()["outcome"] == "exhausted"   # no automatic new window
    r = renew(admin_client, intent)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "BUDGET_NOT_EXHAUSTED")
    assert n(settings, "SELECT count(*) FROM conflict_verify_episodes WHERE case_id = %s", case) == 1
    exactly_one_order(sandbox, intent, posts=1)


def test_after_the_window_closes_a_person_may_renew_once_and_the_old_lookups_stay_counted(client, admin_client,
                                                                                          settings, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    assert verify(admin_client, intent).status_code == 201
    assert run_verify(settings, NoPost(sandbox, lookups=[NOT_FOUND]), env=EARLY).action == "retry_scheduled"
    old = verify_job(settings, case)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET window_started_at = now() - interval '31 minutes' WHERE id = %s", (old["id"],))
    verify_due(settings, case)
    r = run_verify(settings, NoPost(sandbox))
    assert (r.action, r.detail["reason"]) == ("exhausted", cv.EXHAUSTED)   # no lookup after the deadline
    assert n(settings, "SELECT count(*) FROM submission_lookups WHERE job_id = %s", old["id"]) == 1
    q = rid()
    first = renew(admin_client, intent, request_id=q)
    assert first.status_code == 201, first.text
    assert renew(admin_client, intent, request_id=q).json()["replayed"]
    assert first.json()["verification"]["seq"] == 2 and first.json()["previous_episode_id"] is not None
    again = renew(admin_client, intent)                   # the new window has not even opened
    assert (again.status_code, again.json()["error"]["code"]) == (409, "BUDGET_NOT_EXHAUSTED")
    assert n(settings, "SELECT count(*) FROM submission_lookups WHERE job_id = %s", old["id"]) == 1
    assert run_verify(settings, NoPost(sandbox)).detail["reason"] == cv.PROOF_FOUND
    [c] = conflicts(settings, case)
    assert resolve(admin_client, intent, [c["id"]]).status_code == 201


def test_a_lookup_authorized_by_a_worker_that_died_still_spends_the_budget(client, admin_client, settings, sandbox,
                                                                          erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    assert verify(admin_client, intent).status_code == 201
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = cv.claim(conn)
        assert isinstance(cv.begin(conn, c), submit_worker.LookupAuth)     # authorized, then the worker dies
    expire_verify(settings, case)
    assert run_verify(settings, NoPost(sandbox, lookups=[NOT_FOUND]), env=EARLY).action == "retry_scheduled"
    assert view(admin_client, intent)["verification"]["lookups_used"] == 2


def test_a_destination_wait_is_honored_and_an_unresolved_one_stops_verification(client, admin_client, settings,
                                                                              sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    assert verify(admin_client, intent).status_code == 201
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET remote_not_before = now() + interval '10 minutes' WHERE intent_id = %s "
                     "AND kind = 'submit'", (intent["id"],))
    r = run_verify(settings, NoPost(sandbox))
    assert r.action == "retry_scheduled"
    assert 590 <= n(settings, "SELECT extract(epoch FROM not_before - now()) FROM jobs WHERE id = %s",
                    verify_job(settings, case)["id"]) <= 600
    assert lookups(settings, case)[-1]["job_id"] != verify_job(settings, case)["id"]   # nothing was looked up
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET remote_wait_unresolved = true WHERE intent_id = %s AND kind = 'submit'",
                     (intent["id"],))
    verify_due(settings, case)
    r = run_verify(settings, NoPost(sandbox))
    assert (r.action, r.detail["reason"]) == ("exhausted", cv.REMOTE_WAIT_UNRESOLVED)


def test_late_proof_from_a_claim_that_outlived_the_window_is_still_evidence(client, admin_client, settings, sandbox,
                                                                           erp, case):
    """The budget limits network work, never a decision already justified by saved proof."""
    intent = held_conflict(client, settings, sandbox, erp, case)
    assert verify(admin_client, intent).status_code == 201
    late = VPaused(settings, NoPost(sandbox), "looked_up")
    job = verify_job(settings, case)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE jobs SET window_started_at = now() - interval '31 minutes', "
                     "lease_until = now() - interval '1 second' WHERE id = %s", (job["id"],))
    assert run_verify(settings, NoPost(sandbox)).detail["reason"] == cv.EXHAUSTED
    assert late.release().action == "stale"
    [c] = conflicts(settings, case)
    r = resolve(admin_client, intent, [c["id"]])
    assert r.status_code == 201, r.text
    assert r.json()["resolution"]["proof_lookup_id"] == lookups(settings, case)[-1]["id"]


# --- roles, scope, records -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["viewer", "reviewer", "approver"])
def test_only_admin_operate_verifies_renews_or_resolves_and_readers_may_look(settings, store, role, client, sandbox,
                                                                            erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    who = app_for(settings, store, role)
    assert verify(who, intent).status_code == 403
    assert renew(who, intent).status_code == 403
    assert resolve(who, intent, [1]).status_code == 403
    assert view(who, intent)["open_conflicts"][0]["codes"] == ["CREATED_AND_REJECTED"]


def test_another_scope_sees_no_such_submission(settings, store, client, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    elsewhere = app_for(settings, store, "administrator", scope=f"other-{uuid.uuid4().hex[:8]}")
    assert elsewhere.get(f"/api/submissions/{intent['id']}/conflicts").status_code == 404
    for r in (verify(elsewhere, intent), renew(elsewhere, intent), resolve(elsewhere, intent, [1])):
        assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND")


def test_a_reason_a_request_id_and_the_conflict_set_are_required(client, admin_client, settings, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    assert verify(admin_client, intent, reason="  ").json()["error"]["code"] == "REASON_REQUIRED"
    assert verify(admin_client, intent, request_id="short").json()["error"]["code"] == "INVALID_REQUEST"
    assert resolve(admin_client, intent, []).json()["error"]["code"] == "INVALID_REQUEST"


def test_without_an_open_conflict_there_is_nothing_to_verify(client, admin_client, settings, sandbox, erp, case):
    intent = approve(client, settings, case, erp)
    r = verify(admin_client, intent)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "NO_OPEN_CONFLICT")


def test_the_database_binds_resolutions_to_their_proof_items_and_transaction(client, admin_client, settings, sandbox,
                                                                            erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    proof = proven(admin_client, settings, sandbox, intent, case)
    insert = ("INSERT INTO submission_conflict_resolutions (scope, customer_id, po_normalized, intent_id, case_id, "
              "outcome, proof_lookup_id, order_id, edge, intent_from, case_from, case_to, actor, reason, "
              "client_request_id) SELECT scope, customer_id, po_normalized, id, case_id, 'created', %s, %s, "
              "'adjudicate', status, 'submission_hold', 'submission_hold', 'dev:local', 'by hand', %s "
              "FROM submission_intents WHERE id = %s RETURNING id")
    order = lookups(settings, case)[-1]["order_id"]
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation,
                                                                       match="proof"):
        conn.execute(insert, (proof, "SO-NOT-IT", rid(), intent["id"]))       # names another order
    with pytest.raises(psycopg.errors.CheckViolation, match="closes no conflict"):   # alone: refused at commit
        with psycopg.connect(settings.database_url) as conn:
            conn.execute(insert, (proof, order, rid(), intent["id"]))
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, (proof, order, rid(), intent["id"]))
    # The case edge needs a confirming resolution in the same transaction.
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation,
                                                                       match="resolution confirming"):
        conn.execute("UPDATE submission_intents SET status = 'confirmed', confirmed_lookup_id = %s WHERE id = %s",
                     (proof, intent["id"]))
        transition(conn, case, "submitted", actor="dev:local", reason="by hand")
    assert state(settings, case)["case"] == "submission_hold"
    # After a real resolution: items cannot be added later, rows never change.
    assert resolve(admin_client, intent, [c["id"]]).status_code == 201
    [res] = resolutions(settings, intent)
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation,
                                                                       match="own transaction"):
        conn.execute("INSERT INTO submission_conflict_resolution_items (resolution_id, intent_id, conflict_id) "
                     "VALUES (%s, %s, %s)", (res["id"], intent["id"], c["id"]))
    for table, where in (("submission_conflict_resolutions", "id = %s"),
                         ("submission_conflict_resolution_items", "resolution_id = %s"),
                         ("submission_resolution_evidence", "resolution_id = %s")):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"DELETE FROM {table} WHERE {where}", (res["id"],))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE submission_conflict_resolutions SET reason = 'edited' WHERE id = %s", (res["id"],))
    for table in ("conflict_requests", "conflict_verify_episodes"):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"DELETE FROM {table} WHERE intent_id = %s", (intent["id"],))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO conflict_verify_episodes (scope, customer_id, po_normalized, seq, intent_id, "
                     "case_id, opened_reason, actor, reason) SELECT scope, customer_id, po_normalized, 1, id, case_id, "
                     "'new', 'dev:local', 'second root' FROM submission_intents WHERE id = %s", (intent["id"],))


def test_verification_and_resolution_appear_on_the_case_timeline(client, admin_client, settings, sandbox, erp, case):
    intent = held_conflict(client, settings, sandbox, erp, case)
    [c] = conflicts(settings, case)
    proof = proven(admin_client, settings, sandbox, intent, case)
    r = resolve(admin_client, intent, [c["id"]])
    es = entries(client, case)
    [ep] = of(es, "reconcile.verification_opened")
    [res] = of(es, "reconcile.conflict_resolved")
    assert (ep["actor"], ep["reason"]) == ("dev:local", "Need fresh evidence")
    assert (res["actor"], res["reason"], res["refs"]["conflict_ids"], res["refs"]["proof_lookup_id"]) == \
        ("dev:local", REASON, [c["id"]], proof)
    assert (res["detail"]["edge"], res["detail"]["set_aside"], res["detail"]["corroborating"]) == ("confirm", 1, 1)
    assert res["request_id"] and res["request_id"] == r.headers["X-Request-Id"]
    moved = [e for e in of(es, "case.status_changed") if e["detail"] == {"from": "submission_hold",
                                                                        "to": "submitted"}]
    assert moved and moved[0]["refs"]["resolution_id"] == r.json()["resolution"]["id"]
    assert of(es, "reconcile.conflict_recorded")             # the original conflict is still there
