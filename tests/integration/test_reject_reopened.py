"""Rejecting a case reopened after a verified no-create rejection (RC1-764, ADR 0023; ADR 0022) against real Postgres,
S3 and the sandbox ERP: before and after its carry-forward, the reopening and invalidation left as they are, and the
PO passed to another case that then makes the one order under the same external reference. The rejection record's
reopening and carry-forward are bound to the rejected case and to each other by the database."""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import uuid

import psycopg
import pytest

from harbor.db import connect
from harbor.worker import work_one
from tests.integration.test_approval import approver_settings, case, client  # noqa: F401
from tests.integration.test_corrections import order, text_for
from tests.integration.test_reopen import (  # noqa: F401
    at_most_one_order,
    carry,
    erp,
    fault,
    go,
    http,
    intents,
    reapprove,
    rows,
    sandbox,
)
from tests.integration.test_reopen import reject as erp_rejects
from tests.integration.test_submit_worker import approve as approve_and_intent  # noqa: F401
from tests.integration.test_submit_worker import fresh_dataset  # noqa: F401
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401
from tests.test_extraction import response

REASON = "Customer cancelled after the stock rejection"


def post_reject(client, case_id, revision):
    return client.post(f"/api/cases/{case_id}/reject", json={"revision": revision, "reason": REASON,
                                                             "client_request_id": f"rej-{uuid.uuid4()}"})


def head(settings, case_id) -> dict:
    return rows(settings, "SELECT id, number, kind, reopening_id FROM revisions WHERE case_id = %s "
                          "ORDER BY number DESC LIMIT 1", case_id)[0]


def audit(settings, case_id) -> dict:
    return {"invalidations": rows(settings, "SELECT * FROM approval_invalidations WHERE case_id = %s "
                                            "ORDER BY invalidated_at", case_id),
            "reopenings": rows(settings, "SELECT * FROM case_reopenings WHERE case_id = %s ORDER BY id", case_id),
            "approvals": rows(settings, "SELECT * FROM approvals WHERE case_id = %s ORDER BY approved_at", case_id)}


def raw_rejection(conn, case_id, revision_id, reopening_id, carry_forward_revision_id) -> None:
    conn.execute(
        "INSERT INTO case_rejections (case_id, scope, from_status, revision_id, reason, actor, client_request_id, "
        "fingerprint, identity, reopening_id, carry_forward_revision_id) VALUES (%s, 'harbor', 'draft_ready', %s, "
        "'raw test reason', 'dev:local', %s, %s, '{}', %s, %s)",
        (case_id, revision_id, f"raw-{uuid.uuid4()}", "0" * 64, reopening_id, carry_forward_revision_id))


def refused(settings, error, *args, bind: bool = True) -> psycopg.Error:
    """Insert a rejection row and expect `error`; with bind=False the bind trigger is off for this transaction only,
    so the composite keys are what refuses it."""
    with connect(settings.database_url) as conn, pytest.raises(error) as exc, conn.transaction():
        if not bind:
            conn.execute("ALTER TABLE case_rejections DISABLE TRIGGER case_rejections_bind")
        raw_rejection(conn, *args)
    return exc.value


def test_rejecting_before_the_carry_forward_ends_the_reopening_and_the_po_makes_one_order_elsewhere(
        client, settings, store, sandbox, erp, http, case):
    first = erp_rejects(client, settings, case, erp, http)          # stock rejection: draft_ready, carry-forward due
    number = client.get(f"/api/cases/{case}").json()["case"]["identity"]["po_original"]
    other = paste(client, text_for(number))                         # a later delivery of the same PO
    assert work_one(settings, store, stub(response(order(number))), BUDGET, SNAPSHOT)
    assert rows(settings, "SELECT role FROM case_identities WHERE case_id = %s", other)[0]["role"] == "linked"
    before = audit(settings, case)
    [reopening] = before["reopenings"]

    approved = head(settings, case)                                 # the approved revision is still the head
    r = post_reject(client, case, approved["number"])
    assert r.status_code == 201, r.text
    rejection = r.json()["rejection"]
    assert (rejection["reopening_id"], rejection["carry_forward_revision"]) == (reopening["id"], None)
    assert rejection["identity"]["promoted_case_id"] == other
    assert audit(settings, case) == before                          # invalidation, reopening, approval untouched
    refusal = client.post(f"/api/cases/{case}/carry-forward", json={"revision": approved["number"],
                                                                    "reason": "too late now"})
    assert (refusal.status_code, refusal.json()["error"]["code"]) == (409, "CASE_REJECTED")

    # The promoted case approves and submits under the logical order's reference: one order for the PO.
    second = approve_and_intent(client, settings, other, erp)
    assert second["external_ref"] == first["external_ref"] and second["idempotency_key"] != first["idempotency_key"]
    assert go(settings, erp).action == "submitted"
    at_most_one_order(sandbox, first["external_ref"], intents(settings, other)[0])


def test_rejecting_after_the_carry_forward_records_it_and_cancels_its_validation(client, settings, store, sandbox,
                                                                                erp, http, case):
    erp_rejects(client, settings, case, erp, http)
    assert carry(client, case).status_code == 201
    cf = head(settings, case)
    approved_id = rows(settings, "SELECT revision_id FROM approvals WHERE case_id = %s", case)[0]["revision_id"]
    [reopening] = audit(settings, case)["reopenings"]
    assert cf["kind"] == "carry_forward" and cf["reopening_id"] == reopening["id"]

    # The bind trigger: a record must name the latest reopening and exactly its carry-forward.
    refused(settings, psycopg.errors.CheckViolation, case, cf["id"], reopening["id"], None)
    refused(settings, psycopg.errors.CheckViolation, case, cf["id"], None, None)
    # The composite keys: a revision of this case that is not that reopening's carry-forward, or another case's
    # reopening, is refused even with the trigger off.
    refused(settings, psycopg.errors.ForeignKeyViolation, case, cf["id"], reopening["id"], approved_id, bind=False)
    stranger_po = f"WM-{uuid.uuid4().hex[:8]}"
    stranger = paste(client, text_for(stranger_po))
    assert work_one(settings, store, stub(response(order(stranger_po))), BUDGET, SNAPSHOT)
    err = refused(settings, psycopg.errors.ForeignKeyViolation, stranger, head(settings, stranger)["id"],
                  reopening["id"], None, bind=False)
    assert err.diag.constraint_name == "case_rejections_reopening_id_case_id_fkey"

    r = post_reject(client, case, cf["number"])
    assert r.status_code == 201, r.text
    rejection = r.json()["rejection"]
    assert (rejection["reopening_id"], rejection["carry_forward_revision"]) == (reopening["id"], cf["number"])
    assert [j["kind"] for j in r.json()["cancelled_jobs"]] == ["validate"]   # the carry-forward's validation


def test_after_two_reopenings_the_record_names_the_latest_and_not_the_earlier_carry_forward(client, settings,
                                                                                            sandbox, erp, http, case):
    erp_rejects(client, settings, case, erp, http)
    second = reapprove(client, settings, case, sandbox)               # carry-forward revision 4, approved
    fault(http, second, "reject_before_create")
    assert go(settings, erp).action == "rejected"                     # second reopening, its carry-forward due
    first_ro, second_ro = audit(settings, case)["reopenings"]
    cf1 = rows(settings, "SELECT id FROM revisions WHERE reopening_id = %s", first_ro["id"])[0]["id"]
    now = head(settings, case)
    assert now["id"] == cf1                                           # the earlier carry-forward is the head
    refused(settings, psycopg.errors.CheckViolation, case, now["id"], first_ro["id"], cf1)
    refused(settings, psycopg.errors.ForeignKeyViolation, case, now["id"], second_ro["id"], cf1, bind=False)

    r = post_reject(client, case, now["number"])
    assert r.status_code == 201, r.text
    assert (r.json()["rejection"]["reopening_id"], r.json()["rejection"]["carry_forward_revision"]) == \
        (second_ro["id"], None)
    assert [i["status"] for i in intents(settings, case)] == ["rejected_no_create", "rejected_no_create"]
