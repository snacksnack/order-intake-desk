"""Corrections, exception history and approval readiness (RC1-746, ADR 0018) against real Postgres and S3: a
correction becomes a revision and a report, history follows a blocker across revisions and revalidations, a stale
writer gets 409 with a diff, and approval is refused while a validation is pending."""

import dataclasses
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.db import connect
from harbor.readiness import approval_readiness
from harbor.revisions import RevisionRefused, revise
from harbor.validation import PriceFact
from harbor.validation_jobs import claim, process
from harbor.worker import work_one
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import F, ev, payload, response

SHIP = "200 Wharf Street, Suite 1400, Port Calder, MA 01999"
NOTE = [{"note": "J. Marsh confirmed by phone 12-09 10:40"}]


class Live:
    """Snapshot facts observed `age` seconds ago, with prices that a test can move (the ERP's role)."""

    def __init__(self, age: float = 0):
        self.age, self.prices = age, {}

    def fetch(self, customer_id, skus):
        f = SNAPSHOT.fetch(customer_id, skus)
        return dataclasses.replace(f, observed_at=datetime.now(UTC) - timedelta(seconds=self.age),
                                   prices={**f.prices, **self.prices})


def text_for(po):
    return (f"Whitlock & Marsh LLP\nAccount: WM-20417\nPO Number: {po}\nShip to: {SHIP}\n"
            "2 box blue pens @ 9.60\n2 carton PAP-1001 @ 50.00\n")


def order(po):
    def p(value, seg, quote=None):
        return F("present", value, [ev(seg, quote or value)])
    body = payload()
    body["instructions_in_document"] = []
    body["header"]["buyer_name"] = p("Whitlock & Marsh LLP", "a1.l1")
    body["header"]["buyer_account"] = p("WM-20417", "a1.l2", "Account: WM-20417")
    body["header"]["po_number"] = p(po, "a1.l3", f"PO Number: {po}")
    body["header"]["ship_to"] = p(SHIP, "a1.l4", f"Ship to: {SHIP}")
    blank = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    q1, q2 = "2 box blue pens @ 9.60", "2 carton PAP-1001 @ 50.00"
    pens = {**blank, "description": p("blue pens", "a1.l5", q1), "quantity": p("2", "a1.l5", q1),
            "unit": p("box", "a1.l5", q1), "unit_price": p("9.60", "a1.l5", q1)}
    paper = {**blank, "item_code": p("PAP-1001", "a1.l6", q2), "quantity": p("2", "a1.l6", q2),
             "unit": p("carton", "a1.l6", q2), "unit_price": p("50.00", "a1.l6", q2)}
    body["lines"] = [pens, paper]
    return body


@pytest.fixture
def case(client, settings, store):
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    return case_id


def validate_next(settings, facts):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim(conn)
        assert c is not None
        return process(conn, c, facts)


def view(client, case_id):
    return client.get(f"/api/cases/{case_id}").json()["case"]


def post(client, case_id, revision, corrections):
    return client.post(f"/api/cases/{case_id}/revisions", json={"revision": revision, "corrections": corrections})


def artifact(client, case_id):
    return view(client, case_id)["artifacts"][0]["sha256"]


def pick_pens(reason="buyer's usual blue pens"):
    return {"kind": "select_product", "line": 1, "sku": "PEN-2001", "reason": reason, "evidence": NOTE}


def accept_paper():
    return {"kind": "accept_authoritative_price", "line": 2, "sku": "PAP-1001", "price": "54.00",
            "price_unit": "carton", "currency": "USD", "reason": "buyer agreed to the list price", "evidence": NOTE}


def count(settings, sql, *args):
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute(sql, args).fetchone()[0]


def ready(settings, case_id, expected=None):
    with connect(settings.database_url) as conn, conn.transaction():
        return approval_readiness(conn, case_id, expected)


# --- correction -> revision -> report --------------------------------------------------------------------------------

def test_a_correction_becomes_a_validated_revision(client, settings, case):
    live = Live()
    validate_next(settings, live)
    first = view(client, case)
    assert {(b["code"], b["line"]) for b in first["blockers"]} >= {("AMBIGUOUS_PRODUCT", 1), ("PRICE_MISMATCH", 2)}

    r = post(client, case, 1, [pick_pens()])
    assert r.status_code == 201, r.text
    assert (r.json()["revision"]["number"], r.json()["revision"]["kind"]) == (2, "selection")
    assert view(client, case)["approval"]["refusals"][0]["code"] == "VALIDATION_PENDING"
    validate_next(settings, live)

    r = post(client, case, 2, [accept_paper()])
    assert r.status_code == 201, r.text
    assert r.json()["revision"]["kind"] == "correction" and r.json()["revision"]["validation_job"]
    validate_next(settings, live)
    after = view(client, case)
    assert after["validation"]["revision"] == 3 and after["validation"]["approvable"], after["blockers"]
    assert after["blockers"] == [] and after["approval"]["ready"]
    acc = after["revision"]["acceptances"][0]
    assert (acc["unit_price"], acc["actor"], acc["revision"]) == ("54.00", "dev:local", 3)


def test_a_transcription_needs_a_quote_from_this_cases_original(client, settings, case):
    sha = artifact(client, case)
    good = {"kind": "set_field", "basis": "transcription", "line": 2, "field": "quantity", "value": "3",
            "reason": "misread", "evidence": [{"artifact": sha, "segment": "a1.l6", "quote": "2 carton PAP-1001"}]}
    r = post(client, case, 1, [good])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "EVIDENCE_NOT_VERIFIED")   # the quote says 2, not 3
    wrong_seg = {**good, "value": "2.0", "evidence": [{"artifact": sha, "segment": "a1.l5", "quote": "2 carton"}]}
    assert post(client, case, 1, [wrong_seg]).json()["error"]["code"] == "EVIDENCE_NOT_VERIFIED"
    other = {**good, "evidence": [{"artifact": "cd" * 32, "segment": "a1.l6", "quote": "2 carton"}]}
    assert post(client, case, 1, [other]).json()["error"]["code"] == "EVIDENCE_NOT_IN_CASE"
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == 1

    ok = {**good, "field": "amount", "value": "50.00",
          "evidence": [{"artifact": sha, "segment": "a1.l6", "quote": "PAP-1001 @ 50.00"}]}
    r = post(client, case, 1, [ok])
    assert r.status_code == 201, r.text
    corr = view(client, case)["revision"]["corrections"][0]
    assert (corr["basis"], corr["actor"], corr["revision"], corr["prior"]) == (
        "transcription", "dev:local", 2, {"value": None, "status": "missing", "source": "extraction"})


def test_a_batch_succeeds_or_fails_as_a_whole(client, settings, case):
    bad_unit = {"kind": "set_field", "basis": "instruction", "line": 2, "field": "unit", "value": "pallet",
                "reason": "r", "evidence": NOTE}
    r = post(client, case, 1, [pick_pens(), bad_unit])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "UNIT_NOT_DEFINED")
    jobs = count(settings, "SELECT count(*) FROM jobs WHERE case_id = %s", case)
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == 1
    r = post(client, case, 1, [pick_pens(), pick_pens("again")])
    assert r.json()["error"]["code"] == "CONFLICTING_CORRECTIONS"
    assert count(settings, "SELECT count(*) FROM jobs WHERE case_id = %s", case) == jobs


def test_an_acceptance_is_checked_against_the_servers_report(client, settings, case):
    r = post(client, case, 1, [accept_paper()])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "VALIDATION_PENDING")
    validate_next(settings, Live())
    r = post(client, case, 1, [{**accept_paper(), "price": "50.00"}])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "ACCEPTANCE_MISMATCH")
    assert r.json()["error"]["detail"]["server"]["unit_price"] == "54.00"


# --- capability ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("roles, status", [(("approver",), 403), (("viewer",), 403), (("reviewer", "approver"), 201)])
def test_only_a_reviewer_can_correct(settings, store, case, roles, status):
    app = create_app(dataclasses.replace(settings, dev_roles=roles), store)
    r = TestClient(app, headers=SAME_ORIGIN).post(f"/api/cases/{case}/revisions",
                                                  json={"revision": 1, "corrections": [pick_pens()]})
    assert r.status_code == status, r.text


# --- 409 with a diff (AP-04, AT-17) ----------------------------------------------------------------------------------

def test_a_stale_correction_gets_the_current_revision_and_a_diff(client, settings, case):
    assert post(client, case, 1, [pick_pens()]).status_code == 201
    po = {"kind": "set_field", "basis": "instruction", "field": "po_number", "value": "WM-NEW",
          "reason": "buyer re-issued the PO", "evidence": NOTE}
    assert post(client, case, 2, [po]).status_code == 201
    r = post(client, case, 1, [{**pick_pens(), "sku": "PEN-2002"}])
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "STALE_REVISION" and err["current_revision"]["number"] == 3
    assert [s["number"] for s in err["since"]] == [2, 3]
    by_path = {d["path"]: d for d in err["diff"]}
    assert by_path["lines.1.product"]["after"]["sku"] == "PEN-2001"
    assert by_path["lines.1.product"]["changed_by"]["revision"] == 2
    assert by_path["header.po_number"]["after"] == {"value": "WM-NEW", "status": "present",
                                                    "source": "instruction@r3"}
    assert by_path["header.po_number"]["changed_by"] == {"revision": 3, "actor": "dev:local",
                                                         "reason": "buyer re-issued the PO"}
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == 3

    reval = client.post(f"/api/cases/{case}/revalidate", json={"revision": 1})
    assert reval.status_code == 409 and reval.json()["error"]["current_revision"]["number"] == 3
    assert reval.json()["error"]["diff"]


def test_concurrent_corrections_one_wins_the_rest_get_the_diff(settings, case):
    results, barrier = [], threading.Barrier(6)

    def go(n):
        barrier.wait()
        try:
            results.append(revise(settings.database_url, case, expected_revision=1, actor=f"okta:r{n}",
                                  corrections=[pick_pens(f"writer {n}")]))
        except RevisionRefused as err:
            results.append(err)

    threads = [threading.Thread(target=go, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wins = [r for r in results if isinstance(r, dict)]
    losses = [r for r in results if isinstance(r, RevisionRefused)]
    assert len(wins) == 1 and len(losses) == 5
    assert {(e.status, e.code, e.current) for e in losses} == {(409, "STALE_REVISION", 2)}
    winner = next(s for s in losses[0].detail["since"])["created_by"]
    assert all(e.detail["diff"][0]["changed_by"]["actor"] == winner for e in losses)
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == 2
    assert count(settings, "SELECT count(*) FROM jobs j JOIN revisions r ON r.id = j.revision_id "
                           "WHERE j.case_id = %s AND r.number = 2", case) == 1


# --- exception history -----------------------------------------------------------------------------------------------

def events(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT e.code, e.line, e.event, e.cause, e.actor, rv.number FROM exception_events e "
                            "JOIN exception_history_runs h ON h.report_id = e.report_id "
                            "JOIN revisions rv ON rv.id = h.revision_id WHERE e.case_id = %s ORDER BY e.id",
                            (case_id,)).fetchall()


def test_history_follows_blockers_across_revisions_and_revalidations(client, settings, case):
    live = Live()
    validate_next(settings, live)
    opened = {(e["code"], e["line"]) for e in events(settings, case)}
    assert opened >= {("AMBIGUOUS_PRODUCT", 1), ("PRICE_MISMATCH", 2)}
    assert {e["cause"] for e in events(settings, case)} == {"first_validation"}

    assert post(client, case, 1, [pick_pens()]).status_code == 201
    validate_next(settings, live)
    new = events(settings, case)[len(opened):]
    product = next(e for e in new if e["code"] == "AMBIGUOUS_PRODUCT")
    assert (product["event"], product["cause"], product["actor"], product["number"]) == (
        "resolved", "correction", "dev:local", 2)
    assert not any(e["code"] == "PRICE_MISMATCH" for e in new)    # still open: no second opening

    assert post(client, case, 2, [accept_paper()]).status_code == 201
    validate_next(settings, live)
    price = events(settings, case)[-1]
    assert (price["code"], price["event"], price["cause"], price["actor"]) == ("PRICE_MISMATCH", "resolved",
                                                                              "correction", "dev:local")

    # The ERP moves the price: revalidation reopens the blocker, and nobody's correction is blamed.
    live.prices["PAP-1001"] = PriceFact("carton", Decimal("56.00"))
    assert client.post(f"/api/cases/{case}/revalidate", json={"revision": 3}).status_code == 202
    validate_next(settings, live)
    last = events(settings, case)[-1]
    assert (last["code"], last["event"], last["cause"], last["actor"], last["number"]) == (
        "PRICE_MISMATCH", "reopened", "facts", None, 3)
    hist = {h["code"]: h for h in view(client, case)["exception_history"]}
    assert hist["PRICE_MISMATCH"]["status"] == "open" and hist["AMBIGUOUS_PRODUCT"]["status"] == "resolved"
    assert [e["event"] for e in hist["PRICE_MISMATCH"]["events"]] == ["opened", "resolved", "reopened"]
    assert [e["trigger"] for e in hist["PRICE_MISMATCH"]["events"]] == ["first", "revision", "revalidation"]


def test_an_unrelated_correction_is_not_blamed_for_a_fact_change(client, settings, case):
    live = Live()
    validate_next(settings, live)
    assert post(client, case, 1, [pick_pens()]).status_code == 201
    validate_next(settings, live)
    assert post(client, case, 2, [accept_paper()]).status_code == 201
    validate_next(settings, live)
    # Line 1's quantity changes and, at the same time, the ERP moves line 2's price.
    live.prices["PAP-1001"] = PriceFact("carton", Decimal("56.00"))
    qty = {"kind": "set_field", "basis": "instruction", "line": 1, "field": "quantity", "value": "3",
           "reason": "buyer wants one more box", "evidence": NOTE}
    assert post(client, case, 3, [qty]).status_code == 201
    validate_next(settings, live)
    last = events(settings, case)[-1]
    assert (last["code"], last["line"], last["event"], last["cause"], last["actor"]) == (
        "PRICE_MISMATCH", 2, "reopened", "facts", None)


def test_a_report_on_a_superseded_revision_writes_no_history(client, settings, case):
    assert post(client, case, 1, [pick_pens()]).status_code == 201   # revision 1's job is still queued
    runs = count(settings, "SELECT count(*) FROM exception_history_runs WHERE case_id = %s", case)
    validate_next(settings, Live())                                    # the oldest job: revision 1
    assert count(settings, "SELECT count(*) FROM validation_reports WHERE case_id = %s", case) == 1
    assert count(settings, "SELECT count(*) FROM exception_history_runs WHERE case_id = %s", case) == runs == 0


def test_history_is_append_only(settings, client, case):
    validate_next(settings, Live())
    for table in ("exception_events", "exception_history_runs"):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"DELETE FROM {table} WHERE case_id = %s", (case,))


# --- approval readiness ----------------------------------------------------------------------------------------------

def approvable(client, settings, case, live):
    validate_next(settings, live)
    assert post(client, case, 1, [pick_pens()]).status_code == 201
    validate_next(settings, live)
    assert post(client, case, 2, [accept_paper()]).status_code == 201
    validate_next(settings, live)
    assert ready(settings, case, 3).ready


def test_approval_is_refused_while_a_revalidation_is_pending(client, settings, case):
    live = Live()
    approvable(client, settings, case, live)
    assert client.post(f"/api/cases/{case}/revalidate", json={"revision": 3}).status_code == 202
    r = ready(settings, case, 3)
    assert not r.ready and [x["code"] for x in r.refusals] == ["VALIDATION_PENDING"] and r.revalidating
    assert view(client, case)["revalidating"] is True
    validate_next(settings, live)
    assert ready(settings, case, 3).ready
    assert [x["code"] for x in ready(settings, case, 2).refusals] == ["STALE_REVISION"]


def test_old_facts_refuse_approval(client, settings, case):
    approvable(client, settings, case, Live(age=250))
    assert client.post(f"/api/cases/{case}/revalidate", json={"revision": 3}).status_code == 202
    validate_next(settings, Live(age=400))
    assert [x["code"] for x in ready(settings, case, 3).refusals] == ["NOT_APPROVABLE"]   # the report saw 400 s


def test_identity_blockers_refuse_approval(client, settings, store, case):
    approvable(client, settings, case, Live())
    po = view(client, case)["identity"]["po_original"]
    changed = order(po)
    changed["lines"][1]["quantity"] = F("present", "3", [ev("a1.l6", "3 carton PAP-1001 @ 50.00")])
    later = paste(client, text_for(po).replace("2 carton PAP-1001", "3 carton PAP-1001"))
    assert work_one(settings, store, stub(response(changed)), BUDGET, SNAPSHOT)
    refusals = ready(settings, case, 3).refusals
    assert [(x["code"], x["detail"]["source"]) for x in refusals] == [("POSSIBLE_AMENDMENT", "identity")]
    assert {b["source"] for b in view(client, case)["blockers"]} == {"identity"}
    assert later


def test_freshness_is_measured_after_the_locks_not_at_transaction_start(client, settings, case):
    """An approval that waits for the case row must not judge freshness by the time it started waiting."""
    approvable(client, settings, case, Live(age=296))
    holder = psycopg.connect(settings.database_url)
    holder.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (case,))
    out = {}

    def approve():
        with connect(settings.database_url) as conn, conn.transaction():
            conn.execute("SELECT now()")                  # the transaction starts here, before the lock
            out["r"] = approval_readiness(conn, case, 3)

    t = threading.Thread(target=approve)
    t.start()
    time.sleep(6)
    assert t.is_alive()                                     # waiting on the case row
    holder.rollback()
    holder.close()
    t.join()
    assert [x["code"] for x in out["r"].refusals] == ["VALIDATION_STALE"]


def test_readiness_waits_for_a_correction_in_flight(client, settings, case):
    approvable(client, settings, case, Live())
    with connect(settings.database_url) as conn, conn.transaction():
        assert approval_readiness(conn, case, 3).ready      # holds the case row and the identity key
        t = threading.Thread(target=lambda: revise(
            settings.database_url, case, expected_revision=3, actor="okta:late",
            corrections=[{"kind": "set_field", "basis": "instruction", "line": 1, "field": "quantity",
                          "value": "5", "reason": "r", "evidence": NOTE}]))
        t.start()
        time.sleep(1)
        assert t.is_alive()                                  # the correction waits for the approval
    t.join()
    assert [x["code"] for x in ready(settings, case, 3).refusals] == ["STALE_REVISION"]
    assert [x["code"] for x in ready(settings, case, 4).refusals] == ["VALIDATION_PENDING"]


def test_a_frozen_case_takes_no_correction(client, settings, case):
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE cases SET status = 'approved' WHERE id = %s", (case,))
    r = post(client, case, 1, [pick_pens()])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "CASE_FROZEN")
    assert [x["code"] for x in ready(settings, case, 1).refusals] == ["NOT_REVIEWABLE"]


# --- review round on PR #21 ------------------------------------------------------------------------------------------

def drain(settings, facts):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        while (c := claim(conn)) is not None:
            process(conn, c, facts)


def identity_of(settings, case_id):
    with connect(settings.database_url) as conn:
        row = conn.execute("SELECT ci.role, c.status, l.kind, l.detail FROM case_identities ci "
                           "JOIN cases c ON c.id = ci.case_id LEFT JOIN LATERAL (SELECT kind, detail FROM case_links "
                           "WHERE case_id = ci.case_id ORDER BY id DESC LIMIT 1) l ON true WHERE ci.case_id = %s",
                           (case_id,)).fetchone()
    return row


@pytest.mark.parametrize("price, kind, role", [("54.00", "repeat_content", "repeat"),
                                               ("55.00", "possible_amendment", "linked")])
def test_an_accepted_price_decides_repeat_or_amendment_through_reconciliation(client, settings, store, case, price,
                                                                             kind, role):
    """[P1] Two cases of one PO that differ only in the accepted price: an amendment, never a repeat."""
    po = view(client, case)["identity"]["po_original"]
    later = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    assert identity_of(settings, later)["role"] == "linked"     # an ambiguous line: not provable yet
    live = Live()
    drain(settings, live)
    assert post(client, case, 1, [pick_pens()]).status_code == 201
    drain(settings, live)
    assert post(client, case, 2, [accept_paper()]).status_code == 201
    drain(settings, live)
    assert post(client, later, 1, [pick_pens()]).status_code == 201
    assert identity_of(settings, later)["kind"] == "possible_amendment"   # accepted on one side only
    live.prices["PAP-1001"] = PriceFact("carton", Decimal(price))
    rv = client.post(f"/api/cases/{later}/revalidate", json={"revision": 2})
    assert rv.status_code == 202, rv.text
    drain(settings, live)
    assert post(client, later, 2, [{**accept_paper(), "price": price}]).status_code == 201
    ident = identity_of(settings, later)
    assert (ident["kind"], ident["role"]) == (kind, role)
    if kind == "possible_amendment":
        cmp = ident["detail"]["comparison"]
        assert ident["status"] == "draft_ready" and cmp["provable"] and cmp["differs"] == ["lines"]
        assert ident["detail"]["terms_version"] == "terms-2"


def test_a_settled_ship_to_conflict_stays_in_history(client, settings, store):
    """[P2] An address selection resolves the conflict; the conflict's history keeps its opening."""
    po = f"WM-{uuid.uuid4().hex[:8]}"
    text = text_for(po) + "Deliver to: Loading Dock 4\n"
    body = order(po)
    body["header"]["ship_to"] = F("contradictory", None, [], [
        {"value": SHIP, "evidence": [ev("a1.l4", f"Ship to: {SHIP}")]},
        {"value": "Loading Dock 4", "evidence": [ev("a1.l7", "Deliver to: Loading Dock 4")]}])
    case_id = paste(client, text)
    assert work_one(settings, store, stub(response(body)), BUDGET, SNAPSHOT)
    live = Live()
    drain(settings, live)
    assert ("SOURCE_CONFLICT", None) in {(b["code"], b["line"]) for b in view(client, case_id)["blockers"]}
    address = {"kind": "select_address", "address_id": "ADR-1001-01", "reason": "buyer confirmed Suite 1400",
               "evidence": NOTE}
    assert view(client, case_id)["revision"]["resolution"]["customer"]["customer_id"] == "CUS-1001"
    r = post(client, case_id, 1, [address])
    assert r.status_code == 201, r.text
    drain(settings, live)
    hist = {h["code"]: h for h in view(client, case_id)["exception_history"]}
    conflict = hist["SOURCE_CONFLICT"]
    assert conflict["status"] == "resolved"
    assert [(e["event"], e["cause"]) for e in conflict["events"]] == [("opened", "first_validation"),
                                                                    ("resolved", "correction")]
    assert not any(b["code"] == "SOURCE_CONFLICT" for b in view(client, case_id)["blockers"])


def test_a_same_line_change_does_not_take_the_blame_for_a_price_move(client, settings, case):
    """[P3] Line 2's quantity changes while the ERP moves line 2's price: the price reopens because of the facts."""
    live = Live()
    drain(settings, live)
    assert post(client, case, 1, [pick_pens()]).status_code == 201
    drain(settings, live)
    assert post(client, case, 2, [accept_paper()]).status_code == 201
    drain(settings, live)
    live.prices["PAP-1001"] = PriceFact("carton", Decimal("56.00"))
    qty = {"kind": "set_field", "basis": "instruction", "line": 2, "field": "quantity", "value": "3",
           "reason": "buyer wants a third carton", "evidence": NOTE}
    assert post(client, case, 3, [qty]).status_code == 201
    drain(settings, live)
    price = next(h for h in view(client, case)["exception_history"] if h["code"] == "PRICE_MISMATCH")
    last = price["events"][-1]
    assert (last["event"], last["cause"], last["actor"]) == ("reopened", "facts", None)
    assert last["why"]["facts"]["after"] == [["PAP-1001", "56.00", "carton"]]


def test_a_reviewer_change_and_a_price_move_together_are_mixed(client, settings, case):
    """[P3] The reviewer accepts $54 while the ERP moves to the quoted $50: both changed the rule's inputs."""
    live = Live()
    drain(settings, live)
    assert post(client, case, 1, [pick_pens()]).status_code == 201
    drain(settings, live)
    assert post(client, case, 2, [accept_paper()]).status_code == 201
    live.prices["PAP-1001"] = PriceFact("carton", Decimal("50.00"))
    drain(settings, live)
    price = next(h for h in view(client, case)["exception_history"] if h["code"] == "PRICE_MISMATCH")
    last = price["events"][-1]
    assert (last["event"], last["cause"], last["actor"], last["caused_by_revision"]) == (
        "resolved", "mixed", "dev:local", 3)
    assert last["why"]["inputs_changed"] == ["lines.2.price_acceptance"]
    assert last["why"]["facts"] == {"before": [["PAP-1001", "54.00", "carton"]],
                                    "after": [["PAP-1001", "50.00", "carton"]]}
