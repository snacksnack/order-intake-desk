"""Approval of the exact revision (RC1-747, ADR 0019) against real Postgres and S3: AT-16..19/30, the state path and
its audit, the immutable intent, replays and confirmations, races, and the two crash-injection tests."""

import dataclasses
import json
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from harbor.api.app import create_app
from harbor.approval import ApprovalRefused, Confirmation, approve
from harbor.db import connect
from harbor.hashing import sha256_json
from harbor.revisions import RevisionRefused, revalidate, revise
from harbor.states import transition
from harbor.submission import business_of
from harbor.submission_jobs import claim as claim_submit
from harbor.worker import work_one
from sandbox_erp.contract import OrderPayload
from tests.integration.conftest import SAME_ORIGIN, open_dataset, seed_status
from tests.integration.test_corrections import (
    NOTE,
    Live,
    accept_paper,
    order,
    pick_pens,
    post,
    ready,
    text_for,
    validate_next,
    view,
)
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import F, ev, response

REPO = Path(__file__).resolve().parent.parent.parent


class ErpLive(Live):
    """Live facts as the ERP reports them: source erp, naming a dataset."""

    def fetch(self, customer_id, skus):
        f = super().fetch(customer_id, skus)
        return dataclasses.replace(f, source="erp", detail={"dataset": open_dataset(), "reference_version": "v1"})


BOTH = ("reviewer", "approver")   # one demo identity may hold both capabilities (PRD section 4)


@pytest.fixture
def approver_settings(settings):
    return dataclasses.replace(settings, dev_roles=BOTH)


@pytest.fixture
def client(approver_settings, store):
    return TestClient(create_app(approver_settings, store), headers=SAME_ORIGIN)


@pytest.fixture
def case(client, settings, store):
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    return case_id


def approvable(client, settings, case_id, live=None):
    live = live or ErpLive()
    validate_next(settings, live)
    assert post(client, case_id, 1, [pick_pens()]).status_code == 201
    validate_next(settings, live)
    assert post(client, case_id, 2, [accept_paper()]).status_code == 201
    validate_next(settings, live)
    assert ready(settings, case_id, 3).ready


def preview(client, case_id):
    r = client.get(f"/api/cases/{case_id}/approval")
    assert r.status_code == 200, r.text
    return r.json()


def body_from(p, **over):
    return {"revision": p["revision"]["number"], "report_id": p["report"]["id"], "payload_sha256": p["payload_sha256"],
            "client_request_id": f"req-{uuid.uuid4()}", **over}


def confirmation(body):
    return Confirmation(body["revision"], body["report_id"], body["payload_sha256"], body["client_request_id"])


def counts(settings, case_id):
    with psycopg.connect(settings.database_url) as conn:
        def n(sql):
            return conn.execute(sql, (case_id,)).fetchone()[0]
        return {"approvals": n("SELECT count(*) FROM approvals WHERE case_id = %s"),
                "intents": n("SELECT count(*) FROM submission_intents WHERE case_id = %s"),
                "submit_jobs": n("SELECT count(*) FROM jobs WHERE case_id = %s AND kind = 'submit'"),
                "approved_events": n("SELECT count(*) FROM case_events WHERE case_id = %s AND to_status = 'approved'"),
                "requests": n("SELECT count(*) FROM approval_requests WHERE case_id = %s")}


NONE = {"approvals": 0, "intents": 0, "submit_jobs": 0, "approved_events": 0, "requests": 0}
ONE = {"approvals": 1, "intents": 1, "submit_jobs": 1, "approved_events": 1, "requests": 1}


def status(settings, case_id):
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute("SELECT status FROM cases WHERE id = %s", (case_id,)).fetchone()[0]


def stored_intent(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM submission_intents WHERE case_id = %s", (case_id,)).fetchone()


# --- the approval transaction ----------------------------------------------------------------------------------------

def test_approval_commits_the_approval_intent_job_and_event_together(client, settings, case):
    approvable(client, settings, case)
    p = preview(client, case)
    assert p["readiness"]["ready"] and p["unbuildable"] is None and p["approval"] is None
    assert p["report"]["facts_source"] == "erp" and p["report"]["ruleset_version"] == "validate-1.8"
    body = body_from(p)
    r = client.post(f"/api/cases/{case}/approve", json=body)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["outcome"] == "approved" and not out["replayed"] and out["case_status"] == "approved"
    assert out["approval"]["approved_by"] == "dev:local" and out["approval"]["revision"] == 3
    assert out["intent"]["status"] == "pending" and out["job"]["state"] == "queued"
    assert counts(settings, case) == ONE and status(settings, case) == "approved"

    intent = stored_intent(settings, case)
    cmd = intent["command"]
    # Removing traceability from the stored command reproduces exactly the approved business payload.
    assert business_of(cmd) == p["payload"]
    assert sha256_json(business_of(cmd)) == p["payload_sha256"] == intent["business_sha256"].strip()
    assert sha256_json(cmd) == intent["command_sha256"].strip() == out["approval"]["command_sha256"]
    assert cmd["traceability"] == {"case_id": case, "revision": 3, "approval_id": out["approval"]["id"]}
    OrderPayload.model_validate(cmd)
    assert intent["idempotency_key"] == f"harbor-intent-{intent['id']}"
    assert cmd["external_ref"] == intent["external_ref"] and cmd["dataset"] == open_dataset()

    with connect(settings.database_url) as conn:
        a = conn.execute("SELECT * FROM approvals WHERE case_id = %s", (case,)).fetchone()
        events = conn.execute("SELECT from_status, to_status, actor, ref FROM case_events WHERE case_id = %s "
                              "ORDER BY id", (case,)).fetchall()
    assert a["reference_versions"]["dataset"] == open_dataset() and a["reference_versions"]["reference"] == "v1"
    assert a["reference_versions"]["facts"] and a["client_request_id"] == body["client_request_id"]
    assert a["request_id"] and a["report_id"] == body["report_id"] and a["revision_sha256"].strip() == \
        p["revision"]["payload_sha256"]
    assert [(e["from_status"], e["to_status"]) for e in events] == [
        ("received", "extracting"), ("extracting", "draft_ready"), ("draft_ready", "approved")]
    assert events[-1]["actor"] == "dev:local" and events[-1]["ref"]["approval_id"] == out["approval"]["id"]

    after = preview(client, case)
    assert after["approval"]["approval"]["id"] == out["approval"]["id"] and after["case_status"] == "approved"


def test_the_preview_is_advisory_and_explains_an_unbuildable_payload(client, settings, case):
    approvable(client, settings, case, Live())          # snapshot facts: no ERP provenance
    p = preview(client, case)
    assert p["readiness"]["ready"] and p["payload"] is None and p["payload_sha256"] is None
    assert any("not the ERP" in u for u in p["unbuildable"])
    assert p["evidence"]["lines"][0]["line_ref"] == "L1" and p["evidence"]["decisions"]["acceptances"]
    r = client.post(f"/api/cases/{case}/approve", json=body_from(p, payload_sha256="0" * 64))
    assert (r.status_code, r.json()["error"]["code"]) == (422, "INPUTS_INCONSISTENT")
    assert counts(settings, case) == NONE and status(settings, case) == "draft_ready"


def test_no_service_or_model_identity_can_approve(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    with pytest.raises(psycopg.errors.CheckViolation):
        approve(settings.database_url, case, scope="harbor", actor="service:worker", confirmation=confirmation(body))
    assert counts(settings, case) == NONE and status(settings, case) == "draft_ready"


# --- refusals write nothing (AP-02, AP-04, AT-17) ---------------------------------------------------------------------

def test_a_stale_revision_gets_the_746_conflict_body_and_creates_no_job(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    another = [{"kind": "set_field", "basis": "instruction", "line": 1, "field": "quantity", "value": "3",
                "reason": "buyer called", "evidence": NOTE}]
    assert post(client, case, 3, another).status_code == 201       # another reviewer edits after the preview
    r = client.post(f"/api/cases/{case}/approve", json=body)
    err = r.json()["error"]
    assert (r.status_code, err["code"]) == (409, "STALE_REVISION")
    assert err["current_revision"]["number"] == 4 and err["diff"] and err["since"][0]["number"] == 4
    assert counts(settings, case) == NONE and status(settings, case) == "draft_ready"


def test_a_superseded_report_a_changed_payload_and_a_pending_validation_are_refused(client, settings, case):
    live = ErpLive()
    approvable(client, settings, case, live)
    old = body_from(preview(client, case))
    r = client.post(f"/api/cases/{case}/approve", json={**old, "payload_sha256": "f" * 64})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "PAYLOAD_CHANGED")
    assert r.json()["error"]["payload_sha256"] == old["payload_sha256"]

    assert client.post(f"/api/cases/{case}/revalidate", json={"revision": 3}).status_code == 202
    r = client.post(f"/api/cases/{case}/approve", json=old)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "NOT_READY")
    assert [x["code"] for x in r.json()["error"]["refusals"]] == ["VALIDATION_PENDING"]
    validate_next(settings, live)
    r = client.post(f"/api/cases/{case}/approve", json=old)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "REPORT_SUPERSEDED")
    assert r.json()["error"]["current_report_id"] == preview(client, case)["report"]["id"] != old["report_id"]
    assert counts(settings, case) == NONE


def test_old_facts_are_refused_until_revalidated(client, settings, case):
    approvable(client, settings, case, ErpLive(age=200))
    assert client.post(f"/api/cases/{case}/revalidate", json={"revision": 3}).status_code == 202
    validate_next(settings, ErpLive(age=400))
    r = client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case)))
    assert (r.status_code, r.json()["error"]["code"]) == (422, "NOT_READY")
    assert counts(settings, case) == NONE


# --- requests, replays and confirmations (AT-16) ----------------------------------------------------------------------

def test_an_exact_replay_returns_the_original_result_even_after_the_case_moves_on(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    first = client.post(f"/api/cases/{case}/approve", json=body).json()
    for later in ("submitting", "outcome_unknown", "submitted", "submission_rejected"):
        seed_status(settings, case, later)
        r = client.post(f"/api/cases/{case}/approve", json=body)
        assert r.status_code == 200 and r.json()["replayed"] and r.json()["outcome"] == "approved"
        assert r.json()["approval"]["id"] == first["approval"]["id"] and r.json()["case_status"] == later
    assert counts(settings, case) == ONE


def test_a_reused_request_id_with_another_fingerprint_is_refused(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    assert client.post(f"/api/cases/{case}/approve", json=body).status_code == 201
    for change in ({"report_id": body["report_id"] + 1000}, {"revision": 2}, {"payload_sha256": "a" * 64}):
        r = client.post(f"/api/cases/{case}/approve", json={**body, **change})
        assert (r.status_code, r.json()["error"]["code"]) == (409, "REQUEST_ID_REUSED")
    assert counts(settings, case) == ONE


def test_another_approver_confirming_gets_the_existing_intent_and_no_credit(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    first = client.post(f"/api/cases/{case}/approve", json=body).json()
    for state in ("approved", "submitting", "outcome_unknown", "submitted"):
        if state != "approved":
            seed_status(settings, case, state)
        mine = {**body, "client_request_id": f"second-{uuid.uuid4()}"}
        code, out = approve(settings.database_url, case, scope="harbor", actor="okta:second-approver",
                            confirmation=confirmation(mine))
        assert code == 200 and out["outcome"] == "already_approved" and not out["replayed"]
        assert out["intent"]["id"] == first["intent"]["id"] and out["approval"]["approved_by"] == "dev:local"
        # A different confirmation never makes another intent.
        with pytest.raises(ApprovalRefused) as err:
            approve(settings.database_url, case, scope="harbor", actor="okta:second-approver",
                    confirmation=confirmation({**body, "client_request_id": f"x-{uuid.uuid4()}",
                                               "payload_sha256": "b" * 64}))
        assert (err.value.status, err.value.code) == (409, "ALREADY_APPROVED")
        assert err.value.detail["approval"]["payload_sha256"] == body["payload_sha256"]
    c = counts(settings, case)
    assert (c["approvals"], c["intents"], c["submit_jobs"], c["requests"]) == (1, 1, 1, 5)
    with psycopg.connect(settings.database_url) as conn:
        rows = conn.execute("SELECT actor, outcome FROM approval_requests WHERE case_id = %s ORDER BY created_at",
                            (case,)).fetchall()
    assert rows[0] == ("dev:local", "approved")
    assert {r for r in rows[1:]} == {("okta:second-approver", "confirmed_existing")}


def test_concurrent_approvals_and_a_double_click_make_one_intent(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    bodies = [{**body, "client_request_id": f"c{i}-{uuid.uuid4()}"} for i in range(8)] + [body, body]  # double click

    def go(b):
        return approve(settings.database_url, case, scope="harbor", actor="dev:local", confirmation=confirmation(b))

    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(go, bodies))
    assert sorted(code for code, _ in results) == [200] * 9 + [201]
    assert len({out["intent"]["id"] for _, out in results}) == 1
    assert len({out["approval"]["id"] for _, out in results}) == 1
    c = counts(settings, case)
    assert (c["approvals"], c["intents"], c["submit_jobs"], c["approved_events"], c["requests"]) == (1, 1, 1, 1, 9)


def _held(settings, case_id, body, gate: threading.Event, reached: threading.Event, actor="dev:local"):
    """Approve on a thread that stops just before COMMIT until `gate` is set."""
    out = {}

    def hook(point):
        if point == "approval_before_commit":
            reached.set()
            assert gate.wait(30)

    def run():
        try:
            out["result"] = approve(settings.database_url, case_id, scope="harbor", actor=actor,
                                    confirmation=confirmation(body), hook=hook)
        except BaseException as exc:  # recorded for the test
            out["error"] = exc

    t = threading.Thread(target=run)
    t.start()
    assert reached.wait(30), out.get("error")
    return t, out


def _second_case(client, settings, store):
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    approvable(client, settings, case_id)
    return case_id


def test_one_request_id_on_two_cases_at_once_never_returns_the_other_cases_result(client, settings, store, case):
    approvable(client, settings, case)
    other = _second_case(client, settings, store)
    body_a = body_from(preview(client, case), client_request_id=f"shared-{uuid.uuid4()}")
    body_b = body_from(preview(client, other), client_request_id=body_a["client_request_id"])
    gate, reached = threading.Event(), threading.Event()
    t, out_a = _held(settings, case, body_a, gate, reached)
    result: dict = {}

    def second():
        try:
            result["r"] = approve(settings.database_url, other, scope="harbor", actor="dev:local",
                                  confirmation=confirmation(body_b))
        except BaseException as exc:  # recorded for the test
            result["e"] = exc

    t2 = threading.Thread(target=second)
    t2.start()
    time.sleep(1)
    assert t2.is_alive(), result          # waiting on the request id's primary key held by the first transaction
    gate.set()
    t.join(30)
    t2.join(30)
    assert out_a["result"][0] == 201
    assert isinstance(result.get("e"), ApprovalRefused) and result["e"].code == "REQUEST_ID_REUSED"
    assert counts(settings, other) == NONE and status(settings, other) == "draft_ready"
    assert counts(settings, case) == ONE


# --- races under the shared lock order --------------------------------------------------------------------------------

def test_a_correction_waits_for_an_approval_in_flight_and_is_then_frozen(client, settings, case):
    approvable(client, settings, case)
    gate, reached = threading.Event(), threading.Event()
    t, out = _held(settings, case, body_from(preview(client, case)), gate, reached)
    seen: dict = {}

    def correct():
        try:
            revise(settings.database_url, case, expected_revision=3, actor="okta:late",
                   corrections=[{"kind": "set_field", "basis": "instruction", "line": 1, "field": "quantity",
                                 "value": "5", "reason": "r", "evidence": NOTE}])
        except RevisionRefused as exc:
            seen["code"] = exc.code

    c = threading.Thread(target=correct)
    c.start()
    time.sleep(1)
    assert c.is_alive()
    gate.set()
    t.join(30)
    c.join(30)
    assert out["result"][0] == 201 and seen["code"] == "CASE_FROZEN"
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT max(number) FROM revisions WHERE case_id = %s", (case,)).fetchone()[0] == 3


def test_a_revalidation_waits_for_an_approval_in_flight_and_queues_nothing(client, settings, case):
    approvable(client, settings, case)
    gate, reached = threading.Event(), threading.Event()
    t, out = _held(settings, case, body_from(preview(client, case)), gate, reached)
    seen: dict = {}

    def again():
        try:
            revalidate(settings.database_url, case, expected_revision=3, actor="okta:approver")
        except RevisionRefused as exc:
            seen["code"] = exc.code

    r = threading.Thread(target=again)
    r.start()
    time.sleep(1)
    assert r.is_alive()
    gate.set()
    t.join(30)
    r.join(30)
    assert out["result"][0] == 201 and seen["code"] == "NO_DRAFT"
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM jobs WHERE case_id = %s AND kind = 'validate' AND state = 'queued'",
                            (case,)).fetchone()[0] == 0


def test_an_amendment_waits_for_an_approval_in_flight_and_records_it_frozen(client, settings, store, case):
    approvable(client, settings, case)
    po = view(client, case)["identity"]["po_original"]
    gate, reached = threading.Event(), threading.Event()
    t, out = _held(settings, case, body_from(preview(client, case)), gate, reached)
    changed = order(po)
    changed["lines"][1]["quantity"] = F("present", "3", [ev("a1.l6", "3 carton PAP-1001 @ 50.00")])
    later = paste(client, text_for(po).replace("2 carton PAP-1001", "3 carton PAP-1001"))
    w = threading.Thread(target=work_one, args=(settings, store, stub(response(changed)), BUDGET, SNAPSHOT))
    w.start()
    time.sleep(1)
    assert w.is_alive()                  # the link waits on the identity key the approval holds
    gate.set()
    t.join(30)
    w.join(30)
    assert out["result"][0] == 201
    link = view(client, later)["identity"]["link"]
    assert link["kind"] == "possible_amendment" and link["detail"]["logical_frozen"]
    assert counts(settings, case) == ONE


# --- authorization and scope (AT-18, AT-30) ---------------------------------------------------------------------------

@pytest.mark.parametrize(("roles", "code"), [(("viewer",), 403), (("reviewer",), 403), (("administrator",), 403),
                                             (("approver",), 201)])
def test_only_an_approver_can_approve(settings, store, client, case, roles, code):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    app = create_app(dataclasses.replace(settings, dev_roles=roles), store)
    r = TestClient(app, headers=SAME_ORIGIN).post(f"/api/cases/{case}/approve", json=body)
    assert r.status_code == code, r.text
    assert counts(settings, case) == (ONE if code == 201 else NONE)


def test_another_scope_or_a_guessed_id_looks_absent(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE cases SET scope = 'another-distributor' WHERE id = %s", (case,))
    try:
        for target in (case, str(uuid.uuid4())):
            assert client.get(f"/api/cases/{target}/approval").status_code == 404
            r = client.post(f"/api/cases/{target}/approve", json=body)
            assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND")
    finally:
        with psycopg.connect(settings.database_url) as conn:
            conn.execute("UPDATE cases SET scope = 'harbor' WHERE id = %s", (case,))
    assert counts(settings, case) == NONE


# --- the state path and its audit (PRD 14, AP-06) ---------------------------------------------------------------------

def test_a_direct_update_along_an_allowed_edge_is_refused(settings, case):
    with psycopg.connect(settings.database_url) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE cases SET status = 'approved' WHERE id = %s", (case,))
    assert status(settings, case) == "draft_ready"


def test_a_forbidden_edge_is_refused_even_through_the_transition_path(settings, case):
    with connect(settings.database_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            transition(conn, case, "submitted", actor="okta:x")
    assert status(settings, case) == "draft_ready"


def test_a_transition_context_is_used_once_and_writes_its_event(settings, case):
    with connect(settings.database_url) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            transition(conn, case, "approved", actor="okta:x", reason="test")
            assert conn.execute("SELECT count(*) AS n FROM case_events WHERE case_id = %s AND to_status = "
                                "'approved'", (case,)).fetchone()["n"] == 1
            conn.execute("UPDATE cases SET status = 'linked_repeat' WHERE id = %s", (case,))   # context is spent
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("SELECT set_config('harbor.transition', %s, true)",
                         (json.dumps({"case_id": str(uuid.uuid4()), "from": "draft_ready", "to": "approved",
                                      "actor": "okta:x"}),))
            conn.execute("UPDATE cases SET status = 'approved' WHERE id = %s", (case,))     # another case's context
    assert status(settings, case) == "draft_ready"


def test_a_case_starts_received_and_its_events_are_append_only(settings, case):
    with psycopg.connect(settings.database_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO cases (id, channel, status, submitted_by, scope) "
                         "VALUES (%s, 'paste', 'approved', 'x', 'harbor')", (uuid.uuid4(),))
    with psycopg.connect(settings.database_url) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM case_events WHERE case_id = %s", (case,))
    with psycopg.connect(settings.database_url) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM case_transitions")


# --- the intent cannot change, and only a proven no-create releases it -----------------------------------------------

PROOF = {"classification": "REJECTED", "no_order_created": True, "no_stock_reserved": True, "codes": ["PRICE_CHANGED"]}


def _intent_sql(settings, sql, *args):
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(sql, args)


def test_the_intent_command_is_immutable_and_status_is_no_escape_hatch(client, settings, case):
    approvable(client, settings, case)
    assert client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case))).status_code == 201
    iid = stored_intent(settings, case)["id"]
    refused = [
        ("UPDATE submission_intents SET command = command || '{\"subtotal\": \"0.00\"}' WHERE id = %s",
         psycopg.errors.InsufficientPrivilege),
        ("UPDATE submission_intents SET idempotency_key = 'harbor-intent-other' WHERE id = %s",
         psycopg.errors.InsufficientPrivilege),
        ("UPDATE submission_intents SET external_ref = 'HOS-SOMETHING-ELSE' WHERE id = %s",
         psycopg.errors.InsufficientPrivilege),
        ("UPDATE submission_intents SET status = 'confirmed' WHERE id = %s", psycopg.errors.CheckViolation),
        ("UPDATE submission_intents SET status = 'rejected_no_create' WHERE id = %s", psycopg.errors.CheckViolation),
        ("DELETE FROM submission_intents WHERE id = %s", psycopg.errors.InsufficientPrivilege),
        ("DELETE FROM approvals WHERE case_id = (SELECT case_id FROM submission_intents WHERE id = %s)",
         psycopg.errors.InsufficientPrivilege),
    ]
    for sql, error in refused:
        with pytest.raises(error):
            _intent_sql(settings, sql, iid)
    _intent_sql(settings, "UPDATE submission_intents SET status = 'dispatching' WHERE id = %s", iid)
    for proof in (None, {**PROOF, "no_stock_reserved": False}, {**PROOF, "classification": "UNKNOWN"}):
        with pytest.raises(psycopg.errors.CheckViolation):
            _intent_sql(settings, "UPDATE submission_intents SET status = 'rejected_no_create', no_create_proof = %s "
                                  "WHERE id = %s", Jsonb(proof) if proof else None, iid)
    # RC1-749: even a complete proof is refused unless it names a persisted REJECTED answer to one of this intent's
    # attempts, and confirmation needs a persisted verified receipt. Nothing leaving a terminal state is tested on real
    # outcomes in test_submit_recovery.py.
    with pytest.raises(psycopg.errors.CheckViolation):
        _intent_sql(settings, "UPDATE submission_intents SET status = 'rejected_no_create', no_create_proof = %s "
                              "WHERE id = %s", Jsonb(PROOF), iid)
    with pytest.raises(psycopg.errors.CheckViolation):
        _intent_sql(settings, "UPDATE submission_intents SET status = 'confirmed' WHERE id = %s", iid)


def test_every_open_intent_index_is_released_only_by_a_no_create_rejection(settings):
    with psycopg.connect(settings.database_url) as conn:
        defs = dict(conn.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'submission_intents' "
                                 "AND indexname LIKE 'submission_intents_one_open_%'").fetchall())
    assert set(defs) == {"submission_intents_one_open_per_po", "submission_intents_one_open_per_ref",
                         "submission_intents_one_open_per_case"}
    assert all("UNIQUE" in d and "WHERE (status <> 'rejected_no_create'::text)" in d for d in defs.values())


# --- crash injection (SU-01, AT-19 up to the claim) -------------------------------------------------------------------

def _kill_approval(settings, case_id, body, point):
    cfg = {"settings": dataclasses.replace(settings, dev_roles=BOTH).__dict__, "case_id": case_id, "body": body,
           "kill_at": point}
    return subprocess.run([sys.executable, "-m", "tests.integration.approval_child", json.dumps(cfg)], cwd=REPO,
                          capture_output=True, text=True, timeout=60)


def test_killed_before_commit_leaves_nothing_and_the_retry_makes_exactly_one(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    killed = _kill_approval(settings, case, body, "approval_before_commit")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert counts(settings, case) == NONE and status(settings, case) == "draft_ready"
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM case_events WHERE case_id = %s AND to_status = 'approved'",
                            (case,)).fetchone()[0] == 0
    r = client.post(f"/api/cases/{case}/approve", json=body)
    assert r.status_code == 201, r.text
    assert counts(settings, case) == ONE


def test_killed_after_commit_keeps_everything_and_a_fresh_process_claims_the_job(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    killed = _kill_approval(settings, case, body, "approval_after_commit")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert counts(settings, case) == ONE and status(settings, case) == "approved"

    retry = client.post(f"/api/cases/{case}/approve", json=body)      # the client never saw a response
    assert retry.status_code == 200 and retry.json()["replayed"] and retry.json()["outcome"] == "approved"
    assert counts(settings, case) == ONE

    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim_submit(conn)
    assert c is not None and c.case_id == case and c.token == 1 and c.claims == 1
    assert c.command_sha256 == retry.json()["approval"]["command_sha256"] == sha256_json(c.command)
    assert sha256_json(business_of(c.command)) == body["payload_sha256"]
    assert c.idempotency_key == retry.json()["intent"]["idempotency_key"]
