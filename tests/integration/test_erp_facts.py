"""Live ERP facts end to end (RC1-759): Harbor's worker validates a revision against the sandbox ERP, a price or
stock change made in the ERP is picked up on revalidation and blocks (744's part of AT-25), and an ERP that cannot
be reached gives an incomplete report with unknown checks, never a pass."""

import uuid
from dataclasses import replace

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app as harbor_app
from harbor.db import connect
from harbor.erp import ErpAdapter
from harbor.erp_facts import ErpFacts
from harbor.worker import work_one
from sandbox_erp.app import create_app as sandbox_app
from tests.integration.test_sandbox_erp import ADMIN, API, admin, http, sandbox  # noqa: F401  (fixtures)
from tests.integration.test_worker import BUDGET, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import F, ev, payload, response


def text(po: str) -> str:
    return ("Whitlock & Marsh LLP\nAccount: WM-20417\nPO Number: " + po + "\n"
            "Ship to: 200 Wharf Street, Suite 1400, Port Calder, MA 01999\n"
            "2 carton PAP-1001 $54.00 $108.00\n")


def clean_order(po: str = "WM-7"):
    """Everything resolves and reconciles: approvable on fresh facts at the seeded price and stock."""
    def p(value, seg, quote=None):
        return F("present", value, [ev(seg, quote or value)])
    body = payload()
    body["instructions_in_document"] = []
    body["header"]["buyer_name"] = p("Whitlock & Marsh LLP", "a1.l1")
    body["header"]["buyer_account"] = p("WM-20417", "a1.l2", "Account: WM-20417")
    body["header"]["po_number"] = p(po, "a1.l3", f"PO Number: {po}")
    body["header"]["ship_to"] = p("200 Wharf Street, Suite 1400, Port Calder, MA 01999", "a1.l4")
    blank = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    body["lines"] = [{**blank, "item_code": p("PAP-1001", "a1.l5"), "quantity": p("2", "a1.l5", "2 carton"),
                      "unit": p("carton", "a1.l5"), "unit_price": p("$54.00", "a1.l5"),
                      "amount": p("$108.00", "a1.l5")}]
    return body


@pytest.fixture
def facts(sandbox, http):  # noqa: F811
    admin(http, "/admin/reset")   # every test starts from the seeded prices and stock
    return ErpFacts(ErpAdapter("http://sandbox", API, client=TestClient(sandbox_app(sandbox))))


@pytest.fixture
def case(client, settings, store, facts):
    po = f"WM-{uuid.uuid4().hex[:8]}"   # each test its own PO: the same PO and terms again would be a repeat (RC1-745)
    case_id = paste(client, text(po))
    assert work_one(settings, store, stub(response(clean_order(po))), BUDGET, facts)   # extraction -> revision 1
    assert work_one(settings, store, stub(), BUDGET, facts)                           # its validation
    return case_id


def reports(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT id, approvable, complete, facts, facts_observed_at, report FROM validation_reports "
                            "WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


def revalidate(client, case_id, revision=1):
    return client.post(f"/api/cases/{case_id}/revalidate", json={"revision": revision})


def codes(report) -> set[str]:
    return {e["code"] for e in report["report"]["exceptions"] if e["severity"] == "blocking"}


def test_fresh_erp_facts_make_the_revision_approvable(client, settings, case):
    (r,) = reports(settings, case)
    assert r["approvable"] and r["complete"] and r["facts_observed_at"] is not None
    assert r["facts"]["source"] == "erp" and r["facts"]["versions"] == {"price_list": "v1.1", "catalog": "v1.1"}
    assert r["facts"]["detail"]["dataset"].startswith("harbor-v1-")
    view = client.get(f"/api/cases/{case}").json()["case"]["validation"]
    assert view["approvable"] and view["report_id"] == r["id"]


@pytest.mark.parametrize("change, blocker", [
    ({"customer_id": "CUS-1001", "sku": "PAP-1001", "unit_price": "56.00"}, "PRICE_MISMATCH"),
    ({"sku": "PAP-1001", "on_hand": 15}, "INSUFFICIENT_STOCK"),
])
def test_at25_a_change_in_the_erp_is_picked_up_on_revalidation_and_blocks(client, settings, store, http, facts,  # noqa: F811
                                                                         case, change, blocker):
    truth = admin(http, "/admin/facts", **change)
    assert truth["before"] != truth["after"]
    r = revalidate(client, case)
    assert r.status_code == 202 and r.json()["validation_job"]["queued"] is True
    assert work_one(settings, store, stub(), BUDGET, facts)
    first, second = reports(settings, case)
    assert first["approvable"] and not second["approvable"]       # the earlier report is untouched
    assert codes(second) == {blocker}
    assert client.get(f"/api/cases/{case}").json()["case"]["validation"]["report_id"] == second["id"]
    with connect(settings.database_url) as conn:
        job = conn.execute("SELECT requested_by FROM jobs WHERE id = %s",
                           (r.json()["validation_job"]["job_id"],)).fetchone()
    assert job["requested_by"] == "dev:local"


def test_an_unreachable_erp_gives_an_incomplete_report_never_a_pass(client, settings, store, case):
    down = ErpFacts(ErpAdapter("http://127.0.0.1:9", API, timeout=0.5), sleep=lambda s: None)
    assert revalidate(client, case).status_code == 202
    assert work_one(settings, store, stub(), BUDGET, down)
    _, r = reports(settings, case)
    assert not r["approvable"] and not r["complete"] and r["facts_observed_at"] is None
    assert codes(r) == {"VALIDATION_STALE"} and "unreachable" in " ".join(r["facts"]["errors"])
    outcomes = {c["rule"]: c["outcome"] for c in r["report"]["checks"] if c["rule"].startswith(("line.price",
                                                                                                "stock", "facts"))}
    assert set(outcomes.values()) == {"unknown"}


def test_a_report_without_an_observation_cannot_be_approvable(settings, case):
    (r,) = reports(settings, case)
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("ALTER TABLE validation_reports DISABLE TRIGGER USER")
        conn.execute("UPDATE validation_reports SET facts_observed_at = NULL WHERE id = %s", (r["id"],))


def test_revalidation_queues_at_most_one_pending_job_per_revision(client, case):
    first = revalidate(client, case).json()["validation_job"]
    again = revalidate(client, case).json()["validation_job"]
    assert first["queued"] and not again["queued"] and again["job_id"] == first["job_id"]


def test_revalidation_names_the_current_revision(client, case):
    r = revalidate(client, case, revision=2)
    assert r.status_code == 409 and r.json()["error"]["code"] == "STALE_REVISION"
    assert r.json()["error"]["current_revision"]["number"] == 1


def test_a_viewer_cannot_revalidate(settings, store, case):
    viewer = TestClient(harbor_app(replace(settings, dev_roles=("viewer",)), store),
                        headers={"Origin": "http://testserver"})
    assert revalidate(viewer, case).status_code == 403


def test_fact_changes_are_admin_only_and_logged(http, facts):  # noqa: F811
    r = http.post("/admin/facts", json={"sku": "PAP-1001", "on_hand": 1}, headers={"Authorization": f"Bearer {API}"})
    assert r.status_code == 401
    r = http.post("/admin/facts", json={"sku": "PAP-1001", "on_hand": 1, "unit_price": "1.00"},
                  headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 400
    admin(http, "/admin/facts", sku="PAP-1001", on_hand=12)
    events = http.get("/admin/fault-events", headers={"Authorization": f"Bearer {ADMIN}"}).json()["events"]
    assert events[-1]["kind"] == "set_stock" and events[-1]["ground_truth"]["after"] == 12
