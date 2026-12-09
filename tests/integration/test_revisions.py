"""Draft revisions (RC1-743, AP-01) against real Postgres: revision 1 commits with the extraction result, later
revisions append, stale writers conflict, and a selection never touches reference data."""

import psycopg
import pytest

from harbor.db import connect
from harbor.hashing import sha256_json
from harbor.revisions import RevisionRefused, select
from harbor.worker import work_one
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import F, ev, payload, response

TEXT = ("Whitlock & Marsh LLP\nAccount: WM-20417\nPO Number: WM-7\n"
        "2 cases blue pens\n2 carton PAP-1001\n")


def order_payload():
    def p(value, seg, quote=None):
        return F("present", value, [ev(seg, quote or value)])
    body = payload()
    body["instructions_in_document"] = []
    body["header"]["buyer_name"] = p("Whitlock & Marsh LLP", "a1.l1")
    body["header"]["buyer_account"] = p("WM-20417", "a1.l2", "Account: WM-20417")
    body["header"]["po_number"] = p("WM-7", "a1.l3", "PO Number: WM-7")
    blank = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    pens = {**blank, "description": p("blue pens", "a1.l4", "2 cases blue pens"),
            "quantity": p("2", "a1.l4", "2 cases blue pens"), "unit": p("cases", "a1.l4", "2 cases blue pens")}
    paper = {**blank, "item_code": p("PAP-1001", "a1.l5", "2 carton PAP-1001"),
             "quantity": p("2", "a1.l5", "2 carton PAP-1001"), "unit": p("carton", "a1.l5", "2 carton PAP-1001")}
    body["lines"] = [pens, paper]
    return body


@pytest.fixture
def drafted(client, settings, store):
    case_id = paste(client, TEXT)
    assert work_one(settings, store, stub(response(order_payload())), BUDGET, SNAPSHOT)
    return case_id


def revisions(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM revisions WHERE case_id = %s ORDER BY number", (case_id,)).fetchall()


def pick(sku="PEN-2001", line=1, **over):
    return {"kind": "product", "line": line, "sku": sku, "reason": "Buyer confirmed by email",
            "evidence": "reply 12-09 11:02", **over}


def test_revision_one_is_the_resolved_draft(client, settings, drafted):
    [rev] = revisions(settings, drafted)
    assert (rev["number"], rev["kind"], rev["parent_id"], rev["created_by"]) == (1, "resolved_draft", None,
                                                                                 "service:worker")
    assert rev["payload_sha256"].strip() == sha256_json(rev["payload"])
    res = rev["payload"]["resolution"]
    assert res["customer"]["customer_id"] == "CUS-1001"
    assert [ln["sku"] for ln in res["lines"]] == [None, "PAP-1001"]
    assert [(e["code"], e["line"]) for e in res["exceptions"]] == [("AMBIGUOUS_PRODUCT", 1), ("UNKNOWN_UNIT", 1)]
    assert rev["rule_versions"]["resolver"] and rev["rule_versions"]["reference_catalog"] == "v1.1"
    assert rev["source_set"]["input_hash"] and len(rev["source_set"]["artifacts"]) == 1
    case = client.get(f"/api/cases/{drafted}").json()["case"]
    assert case["revision"]["number"] == 1 and case["revision"]["payload_sha256"] == rev["payload_sha256"].strip()


def test_revisions_are_append_only(settings, drafted):
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE revisions SET reason = 'x' WHERE case_id = %s", (drafted,))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM revisions WHERE case_id = %s", (drafted,))


def test_a_selection_appends_a_revision(settings, drafted):
    out = select(settings.database_url, drafted, expected_revision=1, actor="okta:reviewer@example", selection=pick())
    assert out["number"] == 2
    first, second = revisions(settings, drafted)
    assert (second["kind"], second["parent_id"], second["created_by"]) == ("selection", first["id"],
                                                                          "okta:reviewer@example")
    assert second["extraction_result_id"] == first["extraction_result_id"]
    line = second["payload"]["resolution"]["lines"][0]
    assert (line["status"], line["sku"], line["base_qty"]) == ("selected", "PEN-2001", 288)
    assert second["payload"]["resolution"]["exceptions"] == []
    assert first["payload"]["resolution"]["lines"][0]["sku"] is None     # revision 1 unchanged


def test_a_stale_revision_is_refused(settings, drafted):
    select(settings.database_url, drafted, expected_revision=1, actor="a", selection=pick())
    with pytest.raises(RevisionRefused) as err:
        select(settings.database_url, drafted, expected_revision=1, actor="b", selection=pick("PEN-2009"))
    assert (err.value.status, err.value.code, err.value.current) == (409, "STALE_REVISION", 2)


@pytest.mark.parametrize("selection,code", [
    (pick("PEN-9999"), "UNKNOWN_SKU"),            # AT-08: an invented SKU
    (pick("PEN-2002"), "NOT_A_CANDIDATE"),
    (pick("PAP-1003", line=2), "ALREADY_RESOLVED"),
    (pick(evidence=" "), "EVIDENCE_REQUIRED"),
    ({"kind": "product", "line": "1", "sku": "PEN-2001", "reason": "r", "evidence": "e"}, "BAD_SELECTION"),
])
def test_invalid_selections_write_nothing(settings, drafted, selection, code):
    with pytest.raises(RevisionRefused) as err:
        select(settings.database_url, drafted, expected_revision=1, actor="a", selection=selection)
    assert (err.value.status, err.value.code) == (422, code)
    assert len(revisions(settings, drafted)) == 1


def test_a_case_without_a_draft_cannot_be_revised(client, settings):
    case_id = paste(client, TEXT)
    with pytest.raises(RevisionRefused) as err:
        select(settings.database_url, case_id, expected_revision=1, actor="a", selection=pick())
    assert err.value.code == "NO_DRAFT"
