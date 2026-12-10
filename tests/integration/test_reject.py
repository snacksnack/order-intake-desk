"""Reject an unsubmitted case and release its PO (RC1-764, ADR 0023; PRD section 4, AP-05, section 11) against real
Postgres and S3, and the sandbox ERP for the reopened cases.

Cases are made the way production makes them: a paste, then the worker with a stubbed extraction (no model spend).
Races are held at named points (hooks) and the waiting side is observed blocked on a lock in pg_stat_activity, so each
interleaving is the one the test names, not a timing accident.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import threading
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.approval import ApprovalRefused, Confirmation, approve
from harbor.db import connect
from harbor.identity import CLOSED, normalize_po
from harbor.rejection import RejectionRefused
from harbor.rejection import reject as reject_now
from harbor.revisions import RevisionRefused, revalidate, revise
from harbor.states import transition
from harbor.validation_jobs import MAX_CLAIMS as MAX_VALIDATE_CLAIMS
from harbor.validation_jobs import claim as claim_validate
from harbor.validation_jobs import process as validate_claimed
from harbor.worker import _hold_without_result, work_one
from harbor.worker import claim as claim_extract
from harbor.worker import resume as resume_extraction
from tests.integration.conftest import SAME_ORIGIN, seed_status
from tests.integration.test_approval import (  # noqa: F401
    _held,
    approvable,
    approver_settings,
    body_from,
    case,
    client,
    counts,
    preview,
)
from tests.integration.test_corrections import pick_pens, ready
from tests.integration.test_identity import Checked, links, make, po
from tests.integration.test_identity import order as id_order
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, overloaded, paste, stub  # noqa: F401
from tests.test_extraction import response

REASON = "Customer withdrew the request by phone"


# --- helpers ----------------------------------------------------------------------------------------------------------

def rid() -> str:
    return f"rej-{uuid.uuid4()}"


def post_reject(client, case_id, revision, reason=REASON, request_id=None):
    return client.post(f"/api/cases/{case_id}/reject",
                       json={"revision": revision, "reason": reason, "client_request_id": request_id or rid()})


def q(settings, sql, *args) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchall()


def status(settings, case_id) -> str:
    return q(settings, "SELECT status FROM cases WHERE id = %s", case_id)[0]["status"]


def jobs(settings, case_id) -> list[tuple]:
    return [(j["id"], j["kind"], j["state"], j["rejection_id"]) for j in q(
        settings, "SELECT id, kind, state, rejection_id FROM jobs WHERE case_id = %s ORDER BY id", case_id)]


def identity(settings, case_id) -> dict | None:
    rows = q(settings, "SELECT * FROM case_identities WHERE case_id = %s", case_id)
    return rows[0] if rows else None


def snapshot(settings, case_id) -> dict:
    """Everything a refused rejection must leave unchanged."""
    return {"status": status(settings, case_id),
            "events": q(settings, "SELECT count(*) AS n FROM case_events WHERE case_id = %s", case_id)[0]["n"],
            "jobs": jobs(settings, case_id),
            "identity": identity(settings, case_id),
            "links": len(q(settings, "SELECT id FROM case_links WHERE case_id = %s OR logical_case_id = %s",
                           case_id, case_id)),
            "revisions": q(settings, "SELECT count(*) AS n FROM revisions WHERE case_id = %s", case_id)[0]["n"],
            "rejections": q(settings, "SELECT count(*) AS n FROM case_rejections WHERE case_id = %s",
                            case_id)[0]["n"]}


def wait_for_lock_waiter(settings, n: int = 1, timeout: float = 15) -> None:
    """Until `n` sessions on this database are waiting for a lock (deterministic, unlike a sleep)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with psycopg.connect(settings.database_url) as conn:
            waiting = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                   "AND wait_event_type = 'Lock'").fetchone()[0]
        if waiting >= n:
            return
        time.sleep(0.02)
    raise AssertionError("no session started waiting for a lock")


def held_reject(settings, case_id, revision, point, *later, request_id=None):
    """Reject on a thread that stops at `point` until the returned gate is set. Each point stops once (first try
    only); `later` points get their own gates and reached events in `out`."""
    gate, reached = threading.Event(), threading.Event()
    stops = {point: (gate, reached), **{p: (threading.Event(), threading.Event()) for p in later}}
    out = {"points": [], "stops": stops}

    def hook(p):
        out["points"].append(p)
        if p in stops and not stops[p][1].is_set():
            stops[p][1].set()
            assert stops[p][0].wait(30)

    def run():
        try:
            out["result"] = reject_now(settings.database_url, case_id, scope="harbor", actor="dev:local",
                                       revision=revision, reason=REASON, client_request_id=request_id or rid(),
                                       hook=hook)
        except BaseException as exc:  # recorded for the test
            out["error"] = exc

    t = threading.Thread(target=run)
    t.start()
    assert reached.wait(30), out.get("error")
    return t, gate, out


def technical_hold(client, settings, store) -> str:
    case_id = paste(client)
    work_one(settings, store, stub(overloaded()), BUDGET, SNAPSHOT)
    assert status(settings, case_id) == "technical_hold"
    return case_id


def needs_manual(client, settings) -> str:
    case_id = paste(client)
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim_extract(conn)
        _hold_without_result(conn, c, "PARSE_FAILED:TEST", "needs_manual", "done")
    return case_id


def assert_one_owner(settings, number: str) -> dict:
    """The identity invariant after any rejection: at most one logical case for the PO, every open case with the PO is
    the logical case or linked to it, and every rejected case is released."""
    rows = q(settings, "SELECT ci.case_id, ci.role, ci.logical_case_id, c.status FROM case_identities ci "
                       "JOIN cases c ON c.id = ci.case_id WHERE ci.po_normalized = %s", normalize_po(number))
    logical = [r for r in rows if r["role"] == "logical"]
    assert len(logical) <= 1
    open_rows = [r for r in rows if r["status"] not in CLOSED]
    if open_rows:
        [owner] = logical
        assert owner["status"] not in CLOSED
        for r in open_rows:
            assert r["role"] == "logical" or (r["role"] == "linked" and r["logical_case_id"] == owner["case_id"])
    for r in rows:
        if r["status"] == "rejected":
            assert r["role"] == "released" and r["logical_case_id"] is None
    return {"logical": logical[0]["case_id"] if logical else None}


# --- the rejection transaction ----------------------------------------------------------------------------------------

def test_a_draft_is_rejected_with_its_record_event_cancelled_validation_and_released_po(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    [(job_id, _, state, rejection_id)] = [j for j in jobs(settings, a) if j[1] == "validate"]
    assert (state, rejection_id) == ("queued", None)
    request_id = rid()
    r = post_reject(client, a, 1, request_id=request_id)
    assert r.status_code == 201, r.text
    out = r.json()
    rejection = out["rejection"]
    assert out["case_status"] == "rejected" and not out["replayed"]
    assert (rejection["from_status"], rejection["revision"], rejection["reason"], rejection["actor"]) == \
        ("draft_ready", 1, REASON, "dev:local")
    assert rejection["identity"]["role_before"] == "logical" and rejection["identity"]["promoted_case_id"] is None
    assert out["cancelled_jobs"] == [{"id": job_id, "kind": "validate"}]
    assert (job_id, "validate", "cancelled", rejection["id"]) in jobs(settings, a)
    ident = identity(settings, a)
    assert (ident["role"], ident["logical_case_id"], ident["po_original"]) == ("released", None, number)
    [event] = q(settings, "SELECT * FROM case_events WHERE case_id = %s AND to_status = 'rejected'", a)
    assert (event["from_status"], event["actor"], event["reason"]) == ("draft_ready", "dev:local", REASON)
    assert event["ref"]["rejection_id"] == rejection["id"] and event["ref"]["cancelled_jobs"] == [job_id]
    v = client.get(f"/api/cases/{a}").json()["case"]
    assert v["status"] == "rejected" and v["rejection"]["id"] == rejection["id"] and v["identity"]["blockers"] == []
    # The PO is free: a new case for it becomes its logical case, with no link to the rejected one (PRD's optional
    # link from a new intake to the rejected case is deferred, ADR 0023).
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    assert identity(settings, b)["role"] == "logical" and links(settings, b) == []
    assert_one_owner(settings, number)


def test_a_technical_hold_is_rejected_without_a_revision_and_its_held_extraction_is_cancelled(client, settings,
                                                                                               store):
    a = technical_hold(client, settings, store)
    assert post_reject(client, a, 1).json()["error"]["code"] == "REVISION_NOT_EXPECTED"
    r = post_reject(client, a, None)
    assert r.status_code == 201, r.text
    [(_, kind, state, rejection_id)] = jobs(settings, a)
    assert (kind, state, rejection_id) == ("extract", "cancelled", r.json()["rejection"]["id"])
    assert r.json()["rejection"]["revision"] is None
    assert identity(settings, a) is None
    res = client.post(f"/api/cases/{a}/resume")
    assert res.status_code == 409 and res.json()["error"]["code"] == "CASE_REJECTED"
    assert status(settings, a) == "rejected"


def test_a_needs_manual_case_is_rejected_with_nothing_to_cancel(client, settings):
    a = needs_manual(client, settings)
    r = post_reject(client, a, None)
    assert r.status_code == 201, r.text
    assert r.json()["cancelled_jobs"] == [] and jobs(settings, a)[0][2] == "done"


def test_a_running_validation_finishes_and_its_report_stays_inert(client, settings, store):
    a = make(client, settings, store, po())
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim_validate(conn)
        assert c.case_id == a
        r = post_reject(client, a, 1)
        assert r.status_code == 201 and r.json()["cancelled_jobs"] == []      # a running job is not cancelled
        report_id = validate_claimed(conn, c, SNAPSHOT)                        # it may finish
    assert report_id is not None and jobs(settings, a)[-1][2] == "done"
    assert q(settings, "SELECT * FROM exception_history_runs WHERE report_id = %s", report_id) == []
    assert [x["code"] for x in ready(settings, a).refusals] == ["NOT_REVIEWABLE"]
    assert status(settings, a) == "rejected"


def test_a_linked_case_is_rejected_with_a_released_link_and_unblocks_the_logical_case(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    assert [x["code"] for x in client.get(f"/api/cases/{a}").json()["case"]["identity"]["blockers"]] == \
        ["POSSIBLE_AMENDMENT"]
    r = post_reject(client, b, 1)
    assert r.status_code == 201, r.text
    assert [x["kind"] for x in links(settings, b)] == ["possible_amendment", "released"]
    assert r.json()["rejection"]["identity"]["released_link_id"] == links(settings, b)[-1]["id"]
    assert identity(settings, b)["role"] == "released"
    assert client.get(f"/api/cases/{a}").json()["case"]["identity"]["blockers"] == []
    assert_one_owner(settings, number)


def test_rejecting_the_logical_case_promotes_the_earliest_linked_case_and_compares_the_rest_again(client, settings,
                                                                                                 store):
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    c = make(client, settings, store, number, freight="$12.00")
    r = post_reject(client, a, 1)
    assert r.status_code == 201, r.text
    ident = r.json()["rejection"]["identity"]
    assert ident["promoted_case_id"] == b and len(ident["recompared"]) == 1
    assert [x["kind"] for x in links(settings, b)] == ["possible_amendment", "released"]
    last = links(settings, c)[-1]
    assert (str(last["logical_case_id"]), last["kind"], last["id"]) == (b, "possible_amendment",
                                                                        ident["recompared"][0])
    assert assert_one_owner(settings, number)["logical"] == uuid.UUID(b)
    assert identity(settings, c)["logical_case_id"] == uuid.UUID(b)


# --- requests: replay, reuse, refusals --------------------------------------------------------------------------------

def test_an_exact_replay_returns_the_original_result_and_writes_nothing_more(client, settings, store):
    a = make(client, settings, store, po())
    request_id = rid()
    first = post_reject(client, a, 1, request_id=request_id)
    again = post_reject(client, a, 1, request_id=request_id)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["replayed"] and again.json()["rejection"] == first.json()["rejection"]
    assert len(q(settings, "SELECT id FROM case_events WHERE case_id = %s AND to_status = 'rejected'", a)) == 1
    reused = post_reject(client, a, 1, reason="A different reason", request_id=request_id)
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "REQUEST_ID_REUSED"
    second = post_reject(client, a, 1)
    assert second.status_code == 409 and second.json()["error"]["code"] == "CASE_REJECTED"
    assert second.json()["error"]["rejection"]["id"] == first.json()["rejection"]["id"]


def test_shape_and_revision_refusals_write_nothing(client, settings, store):
    a = make(client, settings, store, po())
    before = snapshot(settings, a)
    cases = [({"revision": 1, "reason": "no", "client_request_id": rid()}, 422, "REASON_REQUIRED"),
             ({"revision": 1, "reason": REASON, "client_request_id": "short"}, 400, "CLIENT_REQUEST_ID_REQUIRED"),
             ({"revision": None, "reason": REASON, "client_request_id": rid()}, 422, "REVISION_REQUIRED"),
             ({"revision": 2, "reason": REASON, "client_request_id": rid()}, 409, "STALE_REVISION")]
    for body, code, error in cases:
        r = client.post(f"/api/cases/{a}/reject", json=body)
        assert (r.status_code, r.json()["error"]["code"]) == (code, error), body
    assert client.post(f"/api/cases/{uuid.uuid4()}/reject",
                       json={"revision": 1, "reason": REASON, "client_request_id": rid()}).status_code == 404
    assert snapshot(settings, a) == before


@pytest.mark.parametrize(("seed", "code"), [
    ("received", "NOT_REJECTABLE"), ("extracting", "NOT_REJECTABLE"), ("approved", "NOT_REJECTABLE"),
    ("submitting", "NOT_REJECTABLE"), ("outcome_unknown", "NOT_REJECTABLE"), ("submission_hold", "NOT_REJECTABLE"),
    ("submitted", "NOT_REJECTABLE"), ("linked_repeat", "NOT_REJECTABLE"),
    ("submission_rejected", "REOPEN_BLOCKED_BY_CONFLICT")])
def test_every_other_state_is_refused_with_no_side_effect(client, settings, store, seed, code):
    if seed == "received":
        a, revision = paste(client), None
    elif seed == "extracting":
        a, revision = paste(client), None
        with connect(settings.database_url) as conn:
            conn.autocommit = True
            claim_extract(conn)
    else:
        a, revision = make(client, settings, store, po()), 1
        seed_status(settings, a, seed)
    before = snapshot(settings, a)
    r = post_reject(client, a, revision)
    assert (r.status_code, r.json()["error"]["code"]) == (409, code)
    assert r.json()["error"]["status"] == seed
    assert snapshot(settings, a) == before


@pytest.mark.parametrize(("roles", "code"), [(("viewer",), 403), (("approver",), 403), (("administrator",), 403),
                                             (("reviewer",), 201)])
def test_only_a_reviewer_can_reject(settings, store, client, roles, code):
    a = make(client, settings, store, po())
    as_role = TestClient(create_app(dataclasses.replace(settings, dev_roles=roles), store), headers=SAME_ORIGIN)
    assert post_reject(as_role, a, 1).status_code == code


def test_no_service_identity_can_reject(client, settings, store):
    a = make(client, settings, store, po())
    with pytest.raises(RejectionRefused) as refused:
        reject_now(settings.database_url, a, scope="harbor", actor="service:worker", revision=1, reason=REASON,
                   client_request_id=rid())
    assert refused.value.code == "PERSON_REQUIRED" and status(settings, a) == "draft_ready"


# --- exit criterion: reject vs approve --------------------------------------------------------------------------------

def test_race_an_approval_committed_first_makes_the_rejection_refuse(client, settings, case):
    approvable(client, settings, case)
    gate, reached = threading.Event(), threading.Event()
    t, out = _held(settings, case, body_from(preview(client, case)), gate, reached)
    rejected: dict = {}
    r = Checked(lambda: rejected.update(r=post_reject(client, case, 3)))
    r.start()
    wait_for_lock_waiter(settings)            # the rejection waits on the case row the approval holds
    gate.set()
    t.join(30)
    r.finish()
    assert out["result"][0] == 201
    assert (rejected["r"].status_code, rejected["r"].json()["error"]["code"]) == (409, "NOT_REJECTABLE")
    assert counts(settings, case)["intents"] == 1 and snapshot(settings, case)["rejections"] == 0
    assert status(settings, case) == "approved"


def test_race_a_rejection_committed_first_makes_the_approval_refuse(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    t, gate, out = held_reject(settings, case, 3, "reject_before_commit")
    approved: dict = {}

    def approve_now():
        try:
            approve(settings.database_url, case, scope="harbor", actor="dev:local",
                    confirmation=Confirmation(body["revision"], body["report_id"], body["payload_sha256"],
                                              body["client_request_id"]))
        except ApprovalRefused as exc:
            approved["code"] = exc.code
            approved["refusals"] = [x["code"] for x in (exc.detail or {}).get("refusals", [])]

    a = Checked(approve_now)
    a.start()
    wait_for_lock_waiter(settings)            # the approval waits on the case row the rejection holds
    gate.set()
    t.join(30)
    a.finish()
    assert out["result"][0] == 201
    assert approved == {"code": "NOT_READY", "refusals": ["NOT_REVIEWABLE"]}
    assert counts(settings, case)["intents"] == 0 and counts(settings, case)["submit_jobs"] == 0
    assert status(settings, case) == "rejected"


# --- exit criterion: reject vs correction -----------------------------------------------------------------------------

def test_race_a_correction_committed_first_makes_the_rejection_stale_and_keeps_its_validation(client, settings, case):
    """The correction commits while the rejection holds only the job rows: the rejection then finds a newer revision,
    answers STALE_REVISION and writes nothing, so the correction's queued validation stays queued (a refusal writes
    nothing)."""
    def correct_now(point):
        if point == "reject_jobs_locked":
            revise(settings.database_url, case, expected_revision=1, actor="okta:corrector",
                   corrections=[pick_pens()])

    with pytest.raises(RevisionRefused) as refused:
        reject_now(settings.database_url, case, scope="harbor", actor="dev:local", revision=1, reason=REASON,
                   client_request_id=rid(), hook=correct_now)
    assert refused.value.code == "STALE_REVISION"
    validations = q(settings, "SELECT j.state, r.number FROM jobs j JOIN revisions r ON r.id = j.revision_id "
                              "WHERE j.case_id = %s AND j.kind = 'validate' ORDER BY j.id", case)
    assert [(v["number"], v["state"]) for v in validations] == [(1, "queued"), (2, "queued")]
    assert status(settings, case) == "draft_ready" and snapshot(settings, case)["rejections"] == 0


def test_race_a_rejection_committed_first_makes_the_correction_refuse(client, settings, case):
    t, gate, out = held_reject(settings, case, 1, "reject_before_commit")
    seen: dict = {}

    def correct():
        try:
            revise(settings.database_url, case, expected_revision=1, actor="okta:corrector",
                   corrections=[pick_pens()])
        except RevisionRefused as exc:
            seen["code"] = exc.code

    c = Checked(correct)
    c.start()
    wait_for_lock_waiter(settings)
    gate.set()
    t.join(30)
    c.finish()
    assert out["result"][0] == 201 and seen["code"] == "CASE_REJECTED"
    assert snapshot(settings, case)["revisions"] == 1
    assert [j[2] for j in jobs(settings, case) if j[1] == "validate"] == ["cancelled"]


# --- exit criterion: reject vs link creation --------------------------------------------------------------------------

def test_race_a_rejection_committed_first_leaves_the_new_case_logical_with_no_link(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    text, body = id_order(number, qty="3", amount="$162.00")
    b = paste(client, text)
    t, gate, out = held_reject(settings, a, 1, "reject_before_commit")
    w = Checked(work_one, settings, store, stub(response(body)), BUDGET, SNAPSHOT)
    w.start()
    wait_for_lock_waiter(settings)             # the link waits on the identity key the rejection holds
    gate.set()
    t.join(30)
    w.finish()
    assert out["result"][0] == 201
    assert identity(settings, b)["role"] == "logical" and links(settings, b) == []
    assert assert_one_owner(settings, number)["logical"] == uuid.UUID(b)


def test_race_a_link_committed_first_is_promoted_by_the_rejection(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    text, body = id_order(number, qty="3", amount="$162.00")
    b = paste(client, text)
    gate, reached = threading.Event(), threading.Event()

    def hold(point):
        if point == "before_finish_commit":
            reached.set()
            assert gate.wait(30)

    w = Checked(work_one, settings, store, stub(response(body)), BUDGET, SNAPSHOT, hold)
    w.start()
    assert reached.wait(30)                    # B's outcome transaction holds the identity key, its link written
    rejected: dict = {}
    r = Checked(lambda: rejected.update(r=post_reject(client, a, 1)))
    r.start()
    wait_for_lock_waiter(settings)             # A's release waits on that key
    gate.set()
    w.finish()
    r.finish()
    assert rejected["r"].status_code == 201, rejected["r"].text
    assert rejected["r"].json()["rejection"]["identity"]["promoted_case_id"] == b
    assert [x["kind"] for x in links(settings, b)] == ["possible_amendment", "released"]
    assert assert_one_owner(settings, number)["logical"] == uuid.UUID(b)


ROUNDS = 10


def test_free_races_of_rejection_and_links_leave_one_logical_case_per_identity(client, settings, store):
    """Measured (RC1-764, ADR 0023): ROUNDS rounds, each racing the rejection of the logical case A against two workers
    finishing amendments B and C of the same PO, released together by a barrier. Every round: the rejection commits,
    exactly one open case owns the PO, the other is linked to it, A is released, and no deadlock or retry escapes."""
    owners = {"b": 0, "c": 0}
    for _ in range(ROUNDS):
        owners[_free_race_round(client, settings, store)] += 1
    assert sum(owners.values()) == ROUNDS


def _free_race_round(client, settings, store) -> str:
    number = po()
    a = make(client, settings, store, number)
    (tb, bb), (tc, bc) = id_order(number, qty="3", amount="$162.00"), id_order(number, freight="$12.00")
    b, c = paste(client, tb), paste(client, tc)
    barrier = threading.Barrier(3)
    out: dict = {}

    def rej():
        barrier.wait()
        out["r"] = reject_now(settings.database_url, a, scope="harbor", actor="dev:local", revision=1,
                              reason=REASON, client_request_id=rid())

    def finish(body):
        barrier.wait()
        work_one(settings, store, stub(response(body)), BUDGET, SNAPSHOT)

    threads = [Checked(rej), Checked(finish, bb), Checked(finish, bc)]
    for t in threads:
        t.start()
    for t in threads:
        t.finish()
    assert out["r"][0] == 201 and status(settings, a) == "rejected"
    assert identity(settings, a)["role"] == "released"
    owner = assert_one_owner(settings, number)["logical"]
    assert owner in (uuid.UUID(b), uuid.UUID(c))
    return "b" if owner == uuid.UUID(b) else "c"


# --- the job-contention retry (the reject/resume deadlock the design must avoid) --------------------------------------

def test_a_job_that_becomes_held_after_the_job_locks_is_retried_and_cancelled(client, settings):
    """Extraction finishes into technical_hold between the rejection's job locks and its case lock. The rejection must
    not lock that job after the case: it rolls back, starts again, and then cancels it."""
    a = paste(client)
    conn = connect(settings.database_url)
    conn.autocommit = True
    c = claim_extract(conn)                                     # running: not eligible at step 1
    seen = []

    def hook(point):
        seen.append(point)
        if point == "reject_jobs_locked" and seen.count(point) == 1:
            seen.append("hold")
            _hold_without_result(conn, c, "PROVIDER_ERROR", "technical_hold", "held")

    try:
        status_code, out = reject_now(settings.database_url, a, scope="harbor", actor="dev:local", revision=None,
                                      reason=REASON, client_request_id=rid(), hook=hook)
    finally:
        conn.close()
    assert status_code == 201 and seen.count("reject_retry") == 1
    assert out["rejection"]["from_status"] == "technical_hold"
    assert [(j[1], j[2]) for j in jobs(settings, a)] == [("extract", "cancelled")]


def test_a_validation_queued_after_the_job_locks_is_retried_and_cancelled(client, settings, store):
    a = make(client, settings, store, po())
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        validate_claimed(conn, claim_validate(conn), SNAPSHOT)    # revision 1 validated: nothing queued
    seen = []

    def hook(point):
        seen.append(point)
        if point == "reject_jobs_locked" and seen.count(point) == 1:
            revalidate(settings.database_url, a, expected_revision=1, actor="okta:approver")

    status_code, out = reject_now(settings.database_url, a, scope="harbor", actor="dev:local", revision=1,
                                  reason=REASON, client_request_id=rid(), hook=hook)
    assert status_code == 201 and seen.count("reject_retry") == 1
    assert [j[2] for j in jobs(settings, a) if j[1] == "validate"] == ["done", "cancelled"]
    assert [x["kind"] for x in out["cancelled_jobs"]] == ["validate"]


def test_a_validation_exhausted_after_the_second_job_read_is_retried_and_cancelled(client, settings, store):
    """The validate worker holds an exhausted job (MAX_CLAIMS, WORKER_LOST) under the job lock alone, without the case
    lock, so a running validation can become held after the rejection's second job read. The transition's trigger then
    refuses (cases_rejected_jobs_cancelled): the rejection rolls back, retries, locks the held job at step 1 and cancels
    it. Before the fix this surfaced as an unhandled CheckViolation (a 500)."""
    a = make(client, settings, store, po())
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        for _ in range(MAX_VALIDATE_CLAIMS + 1):                   # crashed workers: the lease expires each time
            c = claim_validate(conn)
            assert c.case_id == a
            conn.execute("UPDATE jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (c.job_id,))
        assert c.claims == MAX_VALIDATE_CLAIMS + 1
        seen = []

        def hook(point):
            seen.append(point)
            if point == "reject_jobs_checked" and seen.count(point) == 1:
                assert validate_claimed(conn, c, SNAPSHOT) is None   # the real exhaustion path: held, no case lock

        r = TestClient(create_app(settings, store, hook=hook), headers=SAME_ORIGIN)
        res = post_reject(r, a, 1)
    assert res.status_code == 201, res.text
    assert seen.count("reject_retry") == 1
    assert res.json()["cancelled_jobs"] == [{"id": c.job_id, "kind": "validate"}]
    [(job_id, kind, state, rejection_id)] = jobs(settings, a)[1:]
    assert (job_id, state, rejection_id) == (c.job_id, "cancelled", res.json()["rejection"]["id"])
    assert q(settings, "SELECT hold_reason FROM jobs WHERE id = %s", c.job_id)[0]["hold_reason"] == "WORKER_LOST"


def test_race_reject_and_resume_on_a_newly_held_job_cannot_deadlock(client, settings):
    """The interleaving review found: the rejection's first job query sees a running extraction (nothing to lock); the
    extraction finishes into technical_hold; the rejection takes the case row; resume takes the newly held job and
    waits for the case. Locking that job now would deadlock. The rejection sees a new eligible job, rolls back
    (releasing the case), resume completes, and the retried rejection finds the case received: refused, nothing
    written."""
    a = paste(client)
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim_extract(conn)
        t, jobs_gate, out = held_reject(settings, a, None, "reject_jobs_locked", "reject_case_locked")
        _hold_without_result(conn, c, "PROVIDER_ERROR", "technical_hold", "held")   # commits: job held, case held
    # Then stop once the case row is locked, and let resume lock the newly held job and wait for the case.
    case_gate, at_case = out["stops"]["reject_case_locked"]
    jobs_gate.set()
    assert at_case.wait(30), out.get("error")
    resumed: dict = {}
    r = Checked(lambda: resumed.update(ok=resume_extraction(settings.database_url, a, actor="okta:reviewer") or True))
    r.start()
    wait_for_lock_waiter(settings)              # resume holds the held job and waits for the case row
    case_gate.set()
    t.join(30)
    r.finish()
    assert resumed == {"ok": True}
    error = out.get("error")
    assert isinstance(error, RejectionRefused), out
    assert (error.code, error.detail) == ("NOT_REJECTABLE", {"status": "received"})
    assert out["points"].count("reject_retry") == 1
    assert status(settings, a) == "received" and jobs(settings, a)[0][2] == "queued"
    assert snapshot(settings, a)["rejections"] == 0


def test_race_reject_and_resume_on_a_held_job_in_both_commit_orders(client, settings, store):
    # Resume first: the rejection waits for the job row, then finds the case received and refuses.
    a = technical_hold(client, settings, store)
    with connect(settings.database_url) as conn, conn.transaction():
        conn.execute("SELECT 1 FROM jobs WHERE case_id = %s FOR UPDATE", (a,))
        rejected: dict = {}
        r = Checked(lambda: rejected.update(r=post_reject(client, a, None)))
        r.start()
        wait_for_lock_waiter(settings)
        conn.execute("UPDATE jobs SET state = 'queued', resumes = resumes + 1, hold_reason = NULL WHERE case_id = %s",
                     (a,))
        transition(conn, a, "received", actor="okta:reviewer", reason="technical hold resumed",
                   expect_from=("technical_hold",))
    r.finish()
    assert rejected["r"].json()["error"] == {**rejected["r"].json()["error"], "code": "NOT_REJECTABLE",
                                             "status": "received"}
    with psycopg.connect(settings.database_url) as conn:      # so the next worker run takes only the next case
        conn.execute("UPDATE jobs SET state = 'done' WHERE case_id = %s", (a,))
    # Rejection first: resume waits for the job row, then finds it cancelled.
    b = technical_hold(client, settings, store)
    t, gate, out = held_reject(settings, b, None, "reject_before_commit")
    res: dict = {}
    w = Checked(lambda: res.update(r=client.post(f"/api/cases/{b}/resume")))
    w.start()
    wait_for_lock_waiter(settings)
    gate.set()
    t.join(30)
    w.finish()
    assert out["result"][0] == 201
    assert (res["r"].status_code, res["r"].json()["error"]["code"]) == (409, "CASE_REJECTED")


# --- the database's own guards ----------------------------------------------------------------------------------------

def raw_rejection(conn, case_id, from_status, revision_id, **kw) -> int:
    return conn.execute(
        "INSERT INTO case_rejections (case_id, scope, from_status, revision_id, reason, actor, client_request_id, "
        "fingerprint, identity, reopening_id, carry_forward_revision_id) "
        "VALUES (%s, 'harbor', %s, %s, 'raw test reason', 'dev:local', %s, %s, '{}', %s, %s) RETURNING id",
        (case_id, from_status, revision_id, rid(), "0" * 64, kw.get("reopening_id"),
         kw.get("carry_forward_revision_id"))).fetchone()["id"]


def head_id(conn, case_id) -> int:
    return conn.execute("SELECT id FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1",
                        (case_id,)).fetchone()["id"]


def refused_by(settings, fn, constraint: str | None = None, error=psycopg.errors.CheckViolation) -> None:
    with connect(settings.database_url) as conn, pytest.raises(error) as exc, conn.transaction():
        fn(conn)
    if constraint is not None:
        assert exc.value.diag.constraint_name == constraint


def test_the_database_refuses_a_rejection_that_skips_a_step(client, settings, store):
    a = make(client, settings, store, po())

    def no_record(conn):
        transition(conn, a, "rejected", actor="dev:local", reason="r")

    def job_left(conn):
        raw_rejection(conn, a, "draft_ready", head_id(conn, a))
        transition(conn, a, "rejected", actor="dev:local", reason="r")

    def identity_kept(conn):
        rj = raw_rejection(conn, a, "draft_ready", head_id(conn, a))
        conn.execute("UPDATE jobs SET state = 'cancelled', rejection_id = %s WHERE case_id = %s AND state = 'queued'",
                     (rj, a))
        transition(conn, a, "rejected", actor="dev:local", reason="r")

    refused_by(settings, no_record, "cases_rejected_has_record")
    refused_by(settings, job_left, "cases_rejected_jobs_cancelled")
    refused_by(settings, identity_kept, "cases_rejected_identity_released")
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE cases SET status = 'rejected' WHERE id = %s", (a,))
    assert status(settings, a) == "draft_ready"


def test_the_database_refuses_rejecting_a_case_with_an_open_submission(client, settings, case):
    approvable(client, settings, case)
    assert client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case))).status_code == 201
    seed_status(settings, case, "draft_ready")            # pretend the application missed the freeze

    def reject_submitted(conn):
        raw_rejection(conn, case, "draft_ready", head_id(conn, case))
        transition(conn, case, "rejected", actor="dev:local", reason="r")

    refused_by(settings, reject_submitted, "cases_rejected_unsubmitted")


def test_rejection_records_bind_to_their_own_case(client, settings, store):
    a = make(client, settings, store, po())
    b = make(client, settings, store, po())

    def other_revision_checked(conn):           # the bind trigger: not this case's current revision
        raw_rejection(conn, a, "draft_ready", head_id(conn, b))

    def other_revision_fk(conn):                # the composite key, with the trigger out of the way
        conn.execute("ALTER TABLE case_rejections DISABLE TRIGGER case_rejections_bind")
        raw_rejection(conn, a, "draft_ready", head_id(conn, b))

    def job_of_another_case(conn):
        rj = raw_rejection(conn, a, "draft_ready", head_id(conn, a))
        conn.execute("UPDATE jobs SET state = 'cancelled', rejection_id = %s WHERE case_id = %s AND state = 'queued'",
                     (rj, b))

    def wrong_state(conn):
        raw_rejection(conn, a, "technical_hold", None)

    refused_by(settings, other_revision_checked)
    refused_by(settings, other_revision_fk, None, psycopg.errors.ForeignKeyViolation)
    refused_by(settings, job_of_another_case, "jobs_rejection_same_case", psycopg.errors.ForeignKeyViolation)
    refused_by(settings, wrong_state)


def test_rejections_and_cancelled_jobs_never_change_and_rejected_is_terminal(client, settings, store):
    a = make(client, settings, store, po())
    rejection_id = post_reject(client, a, 1).json()["rejection"]["id"]
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE case_rejections SET reason = 'edited reason' WHERE id = %s", (rejection_id,))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM case_rejections WHERE id = %s", (rejection_id,))
    refused_by(settings, lambda conn: conn.execute(
        "UPDATE jobs SET state = 'queued', rejection_id = NULL WHERE rejection_id = %s", (rejection_id,)),
        "jobs_cancelled_final")
    refused_by(settings, lambda conn: transition(conn, a, "draft_ready", actor="dev:local", reason="undo"))
    # A running job is never cancelled.
    b = make(client, settings, store, po())
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim_validate(conn)
    assert c.case_id == b

    def cancel_running(conn):
        rj = raw_rejection(conn, b, "draft_ready", head_id(conn, b))
        conn.execute("UPDATE jobs SET state = 'cancelled', rejection_id = %s WHERE id = %s", (rj, c.job_id))

    refused_by(settings, cancel_running)
