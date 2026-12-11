"""Reopening review after a verified no-create rejection (RC1-767, ADR 0022; PRD SU-07, section 11, AT-25) against real
Postgres, S3 and the sandbox ERP.

A rejection invalidates its approval (append-only) and reopens review in the transaction that records it; a reviewer
carries the approved revision forward, citing the rejection; it is validated against live ERP facts; a replacement
approval mints a new intent and key under the same external reference; an open submission conflict on the PO blocks
reopening, approval and dispatch. Every order count is read from the destination's own tables (orders, reservations,
received requests) after every worker and fault has settled, never from Harbor's status.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from harbor.api.app import create_app
from harbor.approval import Confirmation
from harbor.approval import approve as approve_now
from harbor.db import connect
from harbor.erp import ErpAdapter
from harbor.erp_facts import ErpFacts
from harbor.states import transition
from harbor.submission import business_of
from harbor.submission_jobs import claim as claim_submit
from sandbox_erp.app import create_app as create_sandbox
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_approval import approver_settings, body_from, case, client, preview  # noqa: F401
from tests.integration.test_corrections import NOTE, post, validate_next
from tests.integration.test_sandbox_erp import API, admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (
    NOT_FOUND,
    REJECTION,
    Paused,
    Scripted,
    fresh,
    go,
    until_settled,
)
from tests.integration.test_submit_worker import (  # noqa: F401
    REPO,
    _kill,
    approve,
    destination,
    erp,
    expire_lease,
    fault,
    fresh_dataset,
    skus_of,
)
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, stub  # noqa: F401  (autouse fixture)

REASON = "ERP refused the approved order; deciding a replacement"


# --- helpers ----------------------------------------------------------------------------------------------------------

def intents(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM submission_intents WHERE case_id = %s ORDER BY created_at",
                            (case_id,)).fetchall()


def rows(settings, sql, *args) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchall()


def case_status(settings, case_id) -> str:
    return rows(settings, "SELECT status FROM cases WHERE id = %s", case_id)[0]["status"]


def events(settings, case_id) -> list[tuple]:
    return [(e["from_status"], e["to_status"]) for e in rows(
        settings, "SELECT from_status, to_status FROM case_events WHERE case_id = %s ORDER BY id", case_id)]


def head(client, case_id) -> int:
    return preview(client, case_id)["revision"]["number"]


def erp_facts(sandbox) -> ErpFacts:
    """The ERP's live prices and stock, read through the adapter (RC1-759): what the reviewer's revalidation sees."""
    return ErpFacts(ErpAdapter("http://sandbox", API, client=TestClient(create_sandbox(sandbox))))


def carry(client, case_id, revision=None, reason=REASON):
    return client.post(f"/api/cases/{case_id}/carry-forward",
                       json={"revision": head(client, case_id) if revision is None else revision, "reason": reason})


def reject(client, settings, case_id, erp, http, kind="reject_before_create", **params) -> dict:
    """Approve the case (first round) and let the destination reject it with the no-create guarantee."""
    intent = approve(client, settings, case_id, erp)
    fault(http, intent, kind, **params)
    r = go(settings, erp)
    assert r.action == "rejected", r
    return intent


def reapprove(client, settings, case_id, sandbox) -> dict:
    """Carry forward, validate against live ERP facts, approve the carry-forward. Returns the new intent."""
    assert carry(client, case_id).status_code == 201
    validate_next(settings, erp_facts(sandbox))
    r = client.post(f"/api/cases/{case_id}/approve", json=body_from(preview(client, case_id)))
    assert r.status_code == 201, r.text
    return intents(settings, case_id)[-1]


def restock(http, sku, on_hand=500):
    admin(http, "/admin/facts", sku=sku, on_hand=on_hand)


def at_most_one_order(sandbox, external_ref, final_intent=None) -> dict:
    truth = destination(sandbox, external_ref)
    assert len(truth["orders"]) <= 1
    if final_intent is not None:
        [order] = truth["orders"]
        assert order["payload"] == final_intent["command"]
        assert truth["reserved"] == sum(ln["base_quantity"] for ln in final_intent["command"]["lines"])
    return truth


# --- AT-25: stock changes after review --------------------------------------------------------------------------------

def test_at25_a_stock_rejection_invalidates_the_approval_and_reopens_review_in_one_transaction(client, settings,
                                                                                             sandbox, erp, http, case):
    intent = approve(client, settings, case, erp)
    [approval_before] = rows(settings, "SELECT * FROM approvals WHERE case_id = %s", case)
    sku = skus_of(intent)[0]
    fault(http, intent, "change_stock", sku=sku, on_hand=0)
    r = go(settings, erp)
    assert r.action == "rejected" and r.detail["reopening_id"] is not None

    [i] = intents(settings, case)
    assert i["status"] == "rejected_no_create" and i["no_create_proof"]["attempt_id"] == i["rejected_attempt_id"]
    [inv] = rows(settings, "SELECT * FROM approval_invalidations WHERE intent_id = %s", i["id"])
    assert (inv["approval_id"], inv["case_id"], inv["rejected_attempt_id"]) == (i["approval_id"], i["case_id"],
                                                                              i["rejected_attempt_id"])
    assert inv["reasons"] == ["INSUFFICIENT_STOCK"] and inv["reopen"] == "reopened"
    [ro] = rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s", case)
    assert (ro["intent_id"], ro["approval_id"], ro["from_revision_id"]) == (i["id"], i["approval_id"],
                                                                           approval_before["revision_id"])
    assert ro["id"] == r.detail["reopening_id"]
    # The approval row is never changed: still there, byte for byte.
    assert rows(settings, "SELECT * FROM approvals WHERE case_id = %s", case) == [approval_before]
    assert case_status(settings, case) == "draft_ready"
    assert events(settings, case)[-2:] == [("submitting", "submission_rejected"),
                                           ("submission_rejected", "draft_ready")]
    truth = destination(sandbox, intent["external_ref"])
    assert truth["orders"] == [] and truth["reserved"] == 0



def test_at25_stock_still_short_blocks_then_a_restocked_replacement_gets_a_new_intent_and_key_and_one_order(
        client, settings, sandbox, erp, http, case):
    sku = None
    first = approve(client, settings, case, erp)
    sku = skus_of(first)[0]
    first_body = body_from(preview(client, case))   # what the first approver would resend on a retry
    fault(http, first, "change_stock", sku=sku, on_hand=0)
    assert go(settings, erp).action == "rejected"
    approved_rev = head(client, case)

    # Before the carry-forward: nothing about the spent revision moves.
    p = preview(client, case)
    assert [r["code"] for r in p["readiness"]["refusals"]] == ["CARRY_FORWARD_REQUIRED"] and p["approval"] is None
    again = client.post(f"/api/cases/{case}/approve", json={**first_body, "client_request_id": f"x-{uuid.uuid4()}"})
    assert (again.status_code, again.json()["error"]["code"]) == (409, "CARRY_FORWARD_REQUIRED")
    r = post(client, case, approved_rev, [{"kind": "select_product", "line": 1, "sku": "PEN-2001",
                                           "reason": "same pens", "evidence": NOTE}])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "CARRY_FORWARD_REQUIRED")
    r = client.post(f"/api/cases/{case}/revalidate", json={"revision": approved_rev})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "CARRY_FORWARD_REQUIRED")

    # The carry-forward: a new revision citing the rejection, validated afresh against the ERP: still short, blocked.
    cf = carry(client, case)
    assert cf.status_code == 201, cf.text
    cf = cf.json()["revision"]
    assert (cf["number"], cf["kind"], cf["parent"]) == (approved_rev + 1, "carry_forward", approved_rev)
    assert cf["basis"]["rejected_attempt_id"] == first_id_attempt(settings, first)
    assert cf["basis"]["reasons"] == ["INSUFFICIENT_STOCK"] and cf["basis"]["intent_id"] == str(first["id"])
    validate_next(settings, erp_facts(sandbox))
    p = preview(client, case)
    assert not p["readiness"]["ready"] and p["readiness"]["refusals"][0]["code"] == "NOT_APPROVABLE"
    assert p["report"] is not None and p["revision"]["number"] == cf["number"]
    blocked = client.post(f"/api/cases/{case}/approve", json=body_from(p))
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (422, "NOT_READY")

    # Restocked, revalidated, approved: a new intent and key, the same external reference, one order.
    restock(http, sku)
    assert client.post(f"/api/cases/{case}/revalidate", json={"revision": cf["number"]}).status_code == 202
    validate_next(settings, erp_facts(sandbox))
    r = client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case)))
    assert r.status_code == 201, r.text
    old, new = intents(settings, case)
    assert new["id"] != old["id"] and new["idempotency_key"] == f"harbor-intent-{new['id']}" != old["idempotency_key"]
    assert new["external_ref"] == old["external_ref"] and new["approval_id"] != old["approval_id"]
    assert business_of(new["command"]) == business_of(old["command"])         # unchanged business content
    assert new["command_sha256"] != old["command_sha256"]                      # its own traceability
    approvals = rows(settings, "SELECT revision_number FROM approvals WHERE case_id = %s ORDER BY approved_at", case)
    assert [a["revision_number"] for a in approvals] == [approved_rev, cf["number"]]

    assert until_settled(settings, case, erp)[-1].action == "submitted"
    truth = at_most_one_order(sandbox, new["external_ref"], new)
    assert [r["idempotency_key"] for r in truth["received"]] == [old["idempotency_key"], new["idempotency_key"]]
    assert no_dispatch_after_rejection(settings, case) == 0


def first_id_attempt(settings, intent) -> int:
    return rows(settings, "SELECT rejected_attempt_id FROM submission_intents WHERE id = %s",
                intent["id"])[0]["rejected_attempt_id"]


def no_dispatch_after_rejection(settings, case_id) -> int:
    """Dispatches authorized under a rejected intent's key after Harbor committed its rejection (the invalidation)."""
    return rows(settings, "SELECT count(*) AS n FROM submission_attempts a JOIN approval_invalidations v "
                          "ON v.intent_id = a.intent_id WHERE v.case_id = %s AND a.started_at >= v.invalidated_at",
                case_id)[0]["n"]


def test_at25_a_price_change_needs_the_reviewer_to_accept_the_new_price_on_a_later_revision(client, settings, sandbox,
                                                                                          erp, http, case):
    first = reject(client, settings, case, erp, http, "change_price", sku="PAP-1001", unit_price="58.00")
    [inv] = rows(settings, "SELECT reasons FROM approval_invalidations WHERE case_id = %s", case)
    assert inv["reasons"] and set(inv["reasons"]) <= {"PRICE_CHANGED", "AMOUNT_MISMATCH", "SUBTOTAL_MISMATCH"}
    cf = carry(client, case).json()["revision"]
    validate_next(settings, erp_facts(sandbox))
    assert not preview(client, case)["readiness"]["ready"]                    # the ERP's price differs now
    accept = {"kind": "accept_authoritative_price", "line": 2, "sku": "PAP-1001", "price": "58.00",
              "price_unit": "carton", "currency": "USD", "reason": "buyer agreed to the new list price",
              "evidence": NOTE}
    r = post(client, case, cf["number"], [accept])
    assert r.status_code == 201, r.text
    validate_next(settings, erp_facts(sandbox))
    r = client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case)))
    assert r.status_code == 201, r.text
    assert r.json()["approval"]["revision"] == cf["number"] + 1
    old, new = intents(settings, case)
    assert new["external_ref"] == old["external_ref"] and new["idempotency_key"] != old["idempotency_key"]
    assert new["business_sha256"] != old["business_sha256"]                   # the accepted price changed the order
    assert until_settled(settings, case, erp)[-1].action == "submitted"
    truth = at_most_one_order(sandbox, new["external_ref"], new)
    [line] = [ln for ln in truth["orders"][0]["payload"]["lines"] if ln["sku"] == "PAP-1001"]
    assert line["unit_price"] == "58.00"
    assert first["idempotency_key"] in {r["idempotency_key"] for r in truth["received"]}


# --- the carry-forward ------------------------------------------------------------------------------------------------

def test_a_carry_forward_is_a_reviewers_explicit_revision_citing_the_rejection(client, settings, store, sandbox, erp,
                                                                              http, case):
    assert carry(client, case, revision=1).json()["error"]["code"] in ("NOTHING_TO_CARRY_FORWARD", "STALE_REVISION")
    first = reject(client, settings, case, erp, http)
    rev = head(client, case)
    for roles in (("viewer",), ("approver",), ("administrator",)):
        other = TestClient(create_app(dataclasses.replace(settings, dev_roles=roles), store), headers=SAME_ORIGIN)
        assert carry(other, case, revision=rev).status_code == 403
    for reason in ("", "  ", "x" * 501, None):
        r = client.post(f"/api/cases/{case}/carry-forward", json={"revision": rev, "reason": reason})
        assert r.status_code == 422, (reason, r.text)
    stale_ = carry(client, case, revision=rev - 1)
    assert (stale_.status_code, stale_.json()["error"]["code"]) == (409, "STALE_REVISION")
    assert rows(settings, "SELECT count(*) AS n FROM revisions WHERE case_id = %s", case)[0]["n"] == rev

    r = carry(client, case, revision=rev, reason="  stock back next week; deciding again  ")
    assert r.status_code == 201
    out = r.json()["revision"]
    [parent, cf] = rows(settings, "SELECT * FROM revisions WHERE case_id = %s AND number >= %s ORDER BY number",
                        case, rev)
    [ro] = rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s", case)
    assert (cf["kind"], cf["parent_id"], cf["reopening_id"]) == ("carry_forward", parent["id"], ro["id"])
    assert cf["id"] != parent["id"] and cf["created_by"] == "dev:local"
    assert cf["reason"] == "stock back next week; deciding again"
    assert (cf["payload"], cf["payload_sha256"]) == (parent["payload"], parent["payload_sha256"])   # same content
    assert cf["basis"] == {"reopening_id": ro["id"], "intent_id": str(first["id"]),
                           "approval_id": str(first["approval_id"]),
                           "rejected_attempt_id": first_id_attempt(settings, first), "reasons": ["INJECTED_REJECTION"]}
    # Fresh validation targets the new revision, not its parent.
    [job] = rows(settings, "SELECT * FROM jobs WHERE id = %s", out["validation_job"])
    assert job["revision_id"] == cf["id"] and job["kind"] == "validate"
    validate_next(settings, erp_facts(sandbox))
    [report] = rows(settings, "SELECT revision_id FROM validation_reports WHERE id = %s",
                    preview(client, case)["report"]["id"])
    assert report["revision_id"] == cf["id"]
    # One carry-forward per reopening: a second is refused.
    again = carry(client, case)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "NOTHING_TO_CARRY_FORWARD")


def refused(settings, sql, *args, error=psycopg.errors.CheckViolation, constraint=None):
    with psycopg.connect(settings.database_url) as conn, pytest.raises(error) as err:
        conn.execute(sql, args)
    if constraint is not None:
        assert err.value.diag.constraint_name == constraint


CARRY_SQL = ("INSERT INTO revisions (case_id, number, parent_id, extraction_result_id, kind, payload, payload_sha256, "
             "source_set, rule_versions, created_by, reason, reopening_id, basis) "
             "SELECT case_id, number + 1, id, extraction_result_id, %s, {payload}, payload_sha256, source_set, "
             "rule_versions, 'dev:local', 'a reason', %s, %s FROM revisions WHERE id = %s")

APPROVAL_COPY = ("INSERT INTO approvals SELECT %s, a.case_id, a.scope, r.id, r.number, r.payload_sha256, v.id, "
                 "v.report_sha256, a.ruleset_version, a.reference_versions, a.facts_observed_at, a.facts_age_seconds, "
                 "a.business_sha256, a.command_sha256, a.approved_by, a.approved_at, a.client_request_id, "
                 "a.request_id FROM approvals a JOIN revisions r ON r.case_id = a.case_id AND r.number = %s "
                 "JOIN validation_reports v ON v.revision_id = r.id WHERE a.id = %s ORDER BY v.id DESC LIMIT 1")

INTENT_COPY = ("INSERT INTO submission_intents (id, approval_id, case_id, scope, customer_id, po_normalized, dataset, "
               "external_ref, external_ref_version, idempotency_key, command, business_sha256, command_sha256) "
               "SELECT %s, %s, case_id, scope, customer_id, po_normalized, dataset, %s, external_ref_version, %s, "
               "command, business_sha256, command_sha256 FROM submission_intents WHERE id = %s")


def test_the_database_binds_reopenings_and_carry_forwards_to_their_rejection(client, settings, sandbox, erp, http,
                                                                             case):
    first = reject(client, settings, case, erp, http)
    [ro] = rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s", case)
    [inv] = rows(settings, "SELECT * FROM approval_invalidations WHERE case_id = %s", case)
    [parent] = rows(settings, "SELECT * FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1", case)
    [approval] = rows(settings, "SELECT * FROM approvals WHERE case_id = %s", case)
    basis = {"reopening_id": ro["id"], "intent_id": str(first["id"]), "approval_id": str(first["approval_id"]),
             "rejected_attempt_id": ro["rejected_attempt_id"], "reasons": inv["reasons"]}
    plain = CARRY_SQL.format(payload="payload")

    refused(settings, plain, "correction", None, None, parent["id"], constraint="revisions_carry_forward_first")
    refused(settings, plain, "carry_forward", ro["id"], Jsonb({**basis, "reasons": ["OTHER"]}), parent["id"])
    refused(settings, CARRY_SQL.format(payload="payload || '{\"x\": 1}'"), "carry_forward", ro["id"], Jsonb(basis),
            parent["id"])                                                    # the business content must not change
    # Approving the spent revision again: refused (the reopening trigger runs before UNIQUE (revision_id)).
    refused(settings, APPROVAL_COPY, uuid.uuid4(), parent["number"], approval["id"],
            constraint="approvals_after_carry_forward")
    # One reopening per rejection; reopenings and invalidations never change; no dispatch under a rejected key.
    refused(settings, "INSERT INTO case_reopenings (case_id, intent_id, approval_id, rejected_attempt_id, "
                      "from_revision_id, reopened_by) VALUES (%s, %s, %s, %s, %s, 'dev:local')",
            case, first["id"], first["approval_id"], ro["rejected_attempt_id"], ro["from_revision_id"])
    for sql in ("UPDATE case_reopenings SET reopened_by = 'x' WHERE case_id = %s",
                "DELETE FROM case_reopenings WHERE case_id = %s",
                "UPDATE approval_invalidations SET reasons = '[]' WHERE case_id = %s",
                "DELETE FROM approval_invalidations WHERE case_id = %s"):
        refused(settings, sql, case, error=psycopg.errors.InsufficientPrivilege)
    refused(settings, "INSERT INTO submission_attempts (intent_id, attempt_no, job_id, fencing_token, idempotency_key, "
                      "command_sha256, body_sha256) SELECT i.id, 9, j.id, 99, i.idempotency_key, i.command_sha256, "
                      "i.command_sha256 FROM submission_intents i JOIN jobs j ON j.intent_id = i.id WHERE i.id = %s",
            first["id"], constraint="submission_attempts_open_intent")

    # After the carry-forward: a replacement intent keeps the logical order's reference and uses its own key.
    cf = carry(client, case).json()["revision"]
    validate_next(settings, erp_facts(sandbox))
    cases = (("HOS-ANOTHER-REFERENCE", lambda i: f"harbor-intent-{i}", "submission_intents_same_ref"),
             (first["external_ref"], lambda i: first["idempotency_key"], None))   # the old intent's key
    for ref, key_of, constraint in cases:
        with psycopg.connect(settings.database_url) as conn:
            new_approval, new_id = uuid.uuid4(), uuid.uuid4()
            conn.execute(APPROVAL_COPY, (new_approval, cf["number"], approval["id"]))
            with pytest.raises(psycopg.errors.CheckViolation) as err:
                conn.execute(INTENT_COPY, (new_id, new_approval, ref, key_of(new_id), first["id"]))
            if constraint:
                assert err.value.diag.constraint_name == constraint
            conn.rollback()
    assert len(intents(settings, case)) == 1


# --- crashes: the rejection, its invalidation and the reopening commit together ---------------------------------------

def outcomes(settings, intent) -> list[dict]:
    return rows(settings, "SELECT o.* FROM submission_attempt_outcomes o JOIN submission_attempts a "
                          "ON a.id = o.attempt_id WHERE a.intent_id = %s ORDER BY a.attempt_no", intent["id"])


def attempts(settings, intent) -> list[dict]:
    return rows(settings, "SELECT * FROM submission_attempts WHERE intent_id = %s ORDER BY attempt_no", intent["id"])


def reopenings(settings, case_id) -> list[dict]:
    return rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s ORDER BY id", case_id)


def invalidations(settings, case_id) -> list[dict]:
    return rows(settings, "SELECT * FROM approval_invalidations WHERE case_id = %s ORDER BY invalidated_at", case_id)


def undecided(settings, case_id, intent):
    i = intents(settings, case_id)[-1]
    assert (case_status(settings, case_id), i["status"]) == ("submitting", "dispatching")
    assert invalidations(settings, case_id) == [] and reopenings(settings, case_id) == []


def persisted_rejection(client, settings, sandbox, erp, http, case_id) -> dict:
    """A REJECTED answer persisted as evidence but not decided: worker A's POST was rejected by the real destination;
    the claim was taken over before A recorded it, so A keeps it as `applied = false` evidence."""
    intent = approve(client, settings, case_id, erp)
    fault(http, intent, "reject_before_create")
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case_id)
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        assert claim_submit(conn) is not None                       # the takeover fences A
    assert a.release().action == "stale"
    [o] = outcomes(settings, intent)
    assert (o["classification"], o["applied"]) == ("REJECTED", False)
    undecided(settings, case_id, intent)
    return intent


def test_killed_before_commit_with_the_rejection_already_persisted_reopens_without_another_post(client, settings,
                                                                                                sandbox, erp, http,
                                                                                                case):
    intent = persisted_rejection(client, settings, sandbox, erp, http, case)
    expire_lease(settings, case)
    _kill(settings, sandbox, "rejection_decided")   # decided from the evidence, killed before COMMIT
    undecided(settings, case, intent)               # nothing of the decision survived; the evidence did
    assert len(outcomes(settings, intent)) == 1

    expire_lease(settings, case)
    r = go(settings, erp)
    assert r.action == "rejected" and r.detail["reopening_id"] is not None
    assert len(attempts(settings, intent)) == 1                     # no second POST
    assert len(reopenings(settings, case)) == len(invalidations(settings, case)) == 1
    assert events(settings, case).count(("submission_rejected", "draft_ready")) == 1
    truth = destination(sandbox, intent["external_ref"])
    assert truth["orders"] == [] and [r["idempotency_key"] for r in truth["received"]] == [intent["idempotency_key"]]


def test_killed_before_commit_losing_the_rejection_recovers_by_the_same_key_and_reopens_once(client, settings, sandbox,
                                                                                            erp, http, case):
    intent = approve(client, settings, case, erp)
    fault(http, intent, "reject_before_create")
    _kill(settings, sandbox, "rejection_decided")   # the answer and the decision share one transaction: both lost
    undecided(settings, case, intent)
    assert len(attempts(settings, intent)) == 1 and outcomes(settings, intent) == []

    expire_lease(settings, case)
    results = until_settled(settings, case, erp)
    assert results[-1].action == "rejected" and results[-1].detail["reopening_id"] is not None
    a = attempts(settings, intent)
    assert [x["idempotency_key"] for x in a] == [intent["idempotency_key"]] * 2            # the same key, never new
    last = outcomes(settings, intent)[-1]
    assert last["classification"] == "REJECTED" and last["replayed"]                      # the ERP replayed its answer
    assert intents(settings, case)[-1]["rejected_attempt_id"] == a[-1]["id"]
    assert len(reopenings(settings, case)) == len(invalidations(settings, case)) == 1
    assert events(settings, case).count(("submission_rejected", "draft_ready")) == 1
    truth = destination(sandbox, intent["external_ref"])
    assert truth["orders"] == [] and truth["reserved"] == 0
    assert [r["idempotency_key"] for r in truth["received"]] == [intent["idempotency_key"]] * 2


# --- submission conflicts (deliberately inconsistent destination evidence) --------------------------------------------
#
# The normal sandbox contract never answers both "created" and "rejected, nothing created" for one key. These tests
# build that contradiction on purpose: the real destination commits worker A's order while a scripted answer tells
# worker B that the same key was rejected. Harbor must never send another create for that PO while it is unexplained.

def inconsistent_round_one(client, settings, sandbox, erp, case_id):
    intent = approve(client, settings, case_id, erp)
    a = Paused(settings, fresh(sandbox), "sent")       # the destination committed A's order; A has not recorded it
    expire_lease(settings, case_id)
    r = go(settings, Scripted(sandbox, sends=[REJECTION], lookups=[NOT_FOUND]))
    assert r.action == "rejected" and r.detail["reopening_id"] is not None
    return intent, a


def conflicts_of(settings, case_id) -> list[dict]:
    return rows(settings, "SELECT * FROM submission_conflicts WHERE case_id = %s ORDER BY id", case_id)


def counts(settings, case_id) -> dict:
    with connect(settings.database_url) as conn:
        def n(sql):
            return conn.execute(sql, (case_id,)).fetchone()["n"]
        return {"approvals": n("SELECT count(*) AS n FROM approvals WHERE case_id = %s"),
                "intents": n("SELECT count(*) AS n FROM submission_intents WHERE case_id = %s"),
                "submit_jobs": n("SELECT count(*) AS n FROM jobs WHERE case_id = %s AND kind = 'submit'"),
                "requests": n("SELECT count(*) AS n FROM approval_requests WHERE case_id = %s")}


def test_a_conflict_recorded_after_reopening_refuses_the_replacement_approval_end_to_end(client, settings, sandbox,
                                                                                        erp, case):
    first, a = inconsistent_round_one(client, settings, sandbox, erp, case)
    assert a.release().action == "stale"                # A's CREATED answer arrives: a conflict on the PO
    [c] = conflicts_of(settings, case)
    assert c["codes"] == ["CREATED_AND_REJECTED"]
    assert case_status(settings, case) == "draft_ready"   # reviewable, but nothing can be approved for this PO
    assert carry(client, case).status_code == 201
    validate_next(settings, erp_facts(sandbox))
    p = preview(client, case)
    assert "SUBMISSION_CONFLICT" in [r["code"] for r in p["readiness"]["refusals"]]
    before = counts(settings, case)
    r = client.post(f"/api/cases/{case}/approve", json=body_from(p))
    assert (r.status_code, r.json()["error"]["code"]) == (409, "SUBMISSION_CONFLICT")
    assert r.json()["error"]["conflict_id"] == c["id"]
    assert counts(settings, case) == before             # nothing written
    truth = destination(sandbox, first["external_ref"])
    assert len(truth["orders"]) == 1 and truth["orders"][0]["payload"] == first["command"]
    assert {r["idempotency_key"] for r in truth["received"]} == {first["idempotency_key"]}


def test_a_replacement_approved_before_the_conflict_is_held_before_any_dispatch(client, settings, store, sandbox, erp,
                                                                               case, caplog):
    first, a = inconsistent_round_one(client, settings, sandbox, erp, case)
    second = reapprove(client, settings, case, sandbox)
    caplog.set_level("ERROR")
    assert a.release().action == "stale"                # the conflict lands after the replacement committed
    assert any(f"open intent {second['id']}" in rec.message for rec in caplog.records)
    r = go(settings, erp)
    assert r.action == "held" and r.detail["reason"] == "SUBMISSION_CONFLICT"
    assert case_status(settings, case) == "submission_hold"
    assert attempts(settings, second) == []
    # The committed approval is not invalidated after the fact: it stays, and it cannot send.
    assert intents(settings, case)[-1]["status"] == "pending"
    assert len(invalidations(settings, case)) == 1
    admin_client = TestClient(create_app(dataclasses.replace(settings, dev_roles=("administrator",)), store),
                              headers=SAME_ORIGIN)
    res = admin_client.post(f"/api/submissions/{second['id']}/resume",
                            json={"reason": "try again", "client_request_id": f"rs-{uuid.uuid4()}"})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "NOT_RESUMABLE")
    truth = destination(sandbox, first["external_ref"])
    assert len(truth["orders"]) == 1 and truth["orders"][0]["payload"] == first["command"]
    assert {r["idempotency_key"] for r in truth["received"]} == {first["idempotency_key"]}


def test_a_conflict_open_when_a_rejection_is_decided_keeps_the_case_submission_rejected(client, settings, sandbox, erp,
                                                                                       http, case, caplog):
    first, a = inconsistent_round_one(client, settings, sandbox, erp, case)
    second = reapprove(client, settings, case, sandbox)
    fault(http, second, "reject_before_create")
    b = Paused(settings, fresh(sandbox), "sent")        # the replacement's POST was rejected; not yet recorded
    assert a.release().action == "stale"                # the first intent's order surfaces: a conflict
    [c] = conflicts_of(settings, case)
    caplog.set_level("ERROR")
    r = b.release()
    assert r.action == "rejected" and r.detail["reopen_blocked_by"] == [c["id"]]
    assert any("reopening is blocked" in rec.message for rec in caplog.records)
    assert case_status(settings, case) == "submission_rejected"
    assert intents(settings, case)[-1]["status"] == "rejected_no_create"
    inv = invalidations(settings, case)[-1]
    assert (inv["intent_id"], inv["reopen"], inv["blocking_conflicts"]) == (second["id"], "blocked_by_conflict",
                                                                          [c["id"]])
    assert [ro["intent_id"] for ro in reopenings(settings, case)] == [first["id"]]   # none for the second rejection

    cf = carry(client, case)
    assert (cf.status_code, cf.json()["error"]["code"]) == (409, "REOPEN_BLOCKED_BY_CONFLICT")
    r = client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case)))
    assert r.status_code == 409
    refused(settings, "INSERT INTO case_reopenings (case_id, intent_id, approval_id, rejected_attempt_id, "
                      "from_revision_id, reopened_by) SELECT case_id, id, approval_id, rejected_attempt_id, "
                      "(SELECT revision_id FROM approvals WHERE id = approval_id), 'dev:local' "
                      "FROM submission_intents WHERE id = %s", second["id"], constraint="case_reopenings_no_conflict")
    with connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        transition(conn, case, "draft_ready", actor="dev:local", reason="reopen anyway")
    assert rows(settings, "SELECT submission_backfill_rejections('test') AS n")[0]["n"] == 0
    assert case_status(settings, case) == "submission_rejected"
    truth = destination(sandbox, first["external_ref"])
    assert len(truth["orders"]) == 1 and truth["orders"][0]["payload"] == first["command"]


# --- the identity lock serializes conflicts with approvals, in both orders --------------------------------------------

CONFLICT_SQL = ("INSERT INTO submission_conflicts (intent_id, case_id, scope, customer_id, po_normalized, "
                "intent_status, codes, evidence, trigger_ref, detected_by) "
                "SELECT id, case_id, scope, customer_id, po_normalized, status, '[\"CREATED_AND_REJECTED\"]', "
                "'{\"outcomes\": [], \"lookups\": []}', 'test:race', 'test' "
                "FROM submission_intents WHERE id = %s")


def wait_for_identity_waiter(settings, timeout=20.0) -> None:
    """Until some session waits on an advisory lock (the identity key)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if rows(settings, "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")[0]["n"]:
            return
        time.sleep(0.02)
    raise AssertionError("nobody waited on the identity lock")


def ready_replacement(client, settings, sandbox, erp, http, case_id) -> dict:
    first = reject(client, settings, case_id, erp, http)
    assert carry(client, case_id).status_code == 201
    validate_next(settings, erp_facts(sandbox))
    return first


def test_race_a_conflict_committed_first_is_seen_by_the_approval_waiting_on_the_identity_lock(client, settings,
                                                                                             sandbox, erp, http, case):
    first = ready_replacement(client, settings, sandbox, erp, http, case)
    body = body_from(preview(client, case))
    before = counts(settings, case)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(CONFLICT_SQL, (first["id"],))      # holds the identity lock until COMMIT
        out = []
        t = threading.Thread(target=lambda: out.append(client.post(f"/api/cases/{case}/approve", json=body)))
        t.start()
        wait_for_identity_waiter(settings)
        conn.commit()
    t.join(30)
    assert (out[0].status_code, out[0].json()["error"]["code"]) == (409, "SUBMISSION_CONFLICT")
    assert counts(settings, case) == before


def test_race_an_approval_committed_first_is_not_undone_and_its_intent_cannot_dispatch(approver_settings, settings,
                                                                                      store, client, sandbox, erp,
                                                                                      http, case):
    first = ready_replacement(client, settings, sandbox, erp, http, case)
    reached, gate = threading.Event(), threading.Event()

    def hook(point):
        if point == "approval_before_commit":
            reached.set()
            assert gate.wait(30)

    held = TestClient(create_app(approver_settings, store, hook=hook), headers=SAME_ORIGIN)
    out, inserted = [], []
    t1 = threading.Thread(target=lambda: out.append(held.post(f"/api/cases/{case}/approve",
                                                              json=body_from(preview(client, case)))))
    t1.start()
    assert reached.wait(30)                             # the approval holds the identity lock, not yet committed

    def conflict():
        with psycopg.connect(settings.database_url) as conn:
            conn.execute(CONFLICT_SQL, (first["id"],))
            inserted.append(True)

    t2 = threading.Thread(target=conflict)
    t2.start()
    wait_for_identity_waiter(settings)
    assert inserted == []                               # the conflict waits for the approval
    gate.set()
    t1.join(30)
    t2.join(30)
    assert out[0].status_code == 201 and inserted == [True]
    second = intents(settings, case)[-1]
    assert second["status"] == "pending" and len(invalidations(settings, case)) == 1   # the approval stands
    r = go(settings, erp)
    assert r.action == "held" and r.detail["reason"] == "SUBMISSION_CONFLICT"
    assert attempts(settings, second) == []
    assert destination(sandbox, first["external_ref"])["orders"] == []


# --- repeated rejection and concurrent replacement approvals ----------------------------------------------------------

def test_two_rejections_then_an_order_three_intents_three_keys_one_reference_one_order(client, settings, sandbox, erp,
                                                                                      http, case):
    first = reject(client, settings, case, erp, http)
    second = reapprove(client, settings, case, sandbox)
    fault(http, second, "reject_before_create")
    assert go(settings, erp).action == "rejected"
    third = reapprove(client, settings, case, sandbox)
    assert until_settled(settings, case, erp)[-1].action == "submitted"

    all_ = intents(settings, case)
    assert [i["id"] for i in all_] == [first["id"], second["id"], third["id"]]
    assert [i["status"] for i in all_] == ["rejected_no_create", "rejected_no_create", "confirmed"]
    assert len({i["idempotency_key"] for i in all_}) == 3 and len({i["external_ref"] for i in all_}) == 1
    approvals = rows(settings, "SELECT revision_number FROM approvals WHERE case_id = %s ORDER BY approved_at", case)
    assert [a["revision_number"] for a in approvals] == [3, 4, 5]
    ros = reopenings(settings, case)
    assert [r["intent_id"] for r in ros] == [first["id"], second["id"]]
    cfs = rows(settings, "SELECT number, reopening_id FROM revisions WHERE case_id = %s AND kind = 'carry_forward' "
                         "ORDER BY number", case)
    assert [(c["number"], c["reopening_id"]) for c in cfs] == [(4, ros[0]["id"]), (5, ros[1]["id"])]
    truth = at_most_one_order(sandbox, third["external_ref"], third)
    assert [r["idempotency_key"] for r in truth["received"]] == [i["idempotency_key"] for i in all_]
    assert no_dispatch_after_rejection(settings, case) == 0


def test_concurrent_replacement_approvals_make_one_intent(client, settings, sandbox, erp, http, case):
    ready_replacement(client, settings, sandbox, erp, http, case)
    body = body_from(preview(client, case))
    bodies = [{**body, "client_request_id": f"c{i}-{uuid.uuid4()}"} for i in range(8)]

    def one(b):
        return approve_now(settings.database_url, case, scope="harbor", actor="dev:local",
                           confirmation=Confirmation(b["revision"], b["report_id"], b["payload_sha256"],
                                                     b["client_request_id"]))

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(one, bodies))
    assert sorted(code for code, _ in results) == [200] * 7 + [201]
    assert len({out["intent"]["id"] for _, out in results}) == 1
    c = counts(settings, case)
    assert (c["approvals"], c["intents"], c["submit_jobs"]) == (2, 2, 2)


# --- migration 0012 on rejections recorded before it ----------------------------------------------------------------

def as_0011_rejection(settings, case_id, intent) -> None:
    """Decide the persisted rejection the way RC1-749 did (no invalidation, case left submission_rejected). The
    deferred invalidation check is off inside this one test transaction only."""
    [o] = outcomes(settings, intent)
    proof = {"classification": "REJECTED", "no_order_created": True, "no_stock_reserved": True,
             "attempt_id": o["attempt_id"], "http_status": o["http_status"], "replayed": o["replayed"], "reasons": []}
    with connect(settings.database_url) as conn, conn.transaction():
        conn.execute("ALTER TABLE submission_intents DISABLE TRIGGER submission_rejection_invalidates")
        conn.execute("UPDATE submission_intents SET status = 'rejected_no_create', no_create_proof = %s, "
                     "rejected_attempt_id = %s WHERE id = %s", (Jsonb(proof), o["attempt_id"], intent["id"]))
        transition(conn, case_id, "submission_rejected", actor="service:submit", reason="as RC1-749 decided it",
                   ref={"reasons": ["INJECTED_REJECTION"], "rejected_by": f"outcome:{o['attempt_id']}"})
        conn.execute("UPDATE jobs SET state = 'done', lease_until = NULL WHERE intent_id = %s", (intent["id"],))
        conn.execute("ALTER TABLE submission_intents ENABLE TRIGGER submission_rejection_invalidates")


def test_the_0012_backfill_invalidates_and_reopens_earlier_rejections_once(client, settings, sandbox, erp, http, case):
    intent = persisted_rejection(client, settings, sandbox, erp, http, case)
    as_0011_rejection(settings, case, intent)
    assert case_status(settings, case) == "submission_rejected" and invalidations(settings, case) == []
    assert rows(settings, "SELECT submission_backfill_rejections('migration:0012') AS n")[0]["n"] == 1
    [inv] = invalidations(settings, case)
    assert (inv["reasons"], inv["reopen"], inv["invalidated_by"]) == (["INJECTED_REJECTION"], "reopened",
                                                                      "migration:0012")
    [ro] = reopenings(settings, case)
    assert ro["intent_id"] == intent["id"] and case_status(settings, case) == "draft_ready"
    [ev] = rows(settings, "SELECT actor FROM case_events WHERE case_id = %s AND from_status = 'submission_rejected'",
                case)
    assert ev["actor"] == "migration:0012"
    assert rows(settings, "SELECT submission_backfill_rejections('migration:0012') AS n")[0]["n"] == 0
    assert len(invalidations(settings, case)) == len(reopenings(settings, case)) == 1
    second = reapprove(client, settings, case, sandbox)            # the backfilled case goes on like any other
    assert second["external_ref"] == intent["external_ref"]


def test_the_0012_backfill_leaves_a_conflicted_rejection_submission_rejected(client, settings, sandbox, erp, http,
                                                                            case):
    intent = persisted_rejection(client, settings, sandbox, erp, http, case)
    as_0011_rejection(settings, case, intent)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(CONFLICT_SQL, (intent["id"],))
    for _ in range(2):
        assert rows(settings, "SELECT submission_backfill_rejections('migration:0012') AS n")[0]["n"] == 0
    [inv] = invalidations(settings, case)
    assert inv["reopen"] == "blocked_by_conflict" and reopenings(settings, case) == []
    assert case_status(settings, case) == "submission_rejected"
