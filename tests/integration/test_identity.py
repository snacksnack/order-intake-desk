"""Repeats, amendments and the freeze against real Postgres (RC1-745; IN-07, AP-05, section 5.4; AT-14/15).

Cases are made the way production makes them: a paste, then the worker with a stubbed extraction (no model spend).
`approve` below stands in for RC1-747's approval transaction: it follows the identity locking protocol (case row,
then the identity key lock, then the blockers) so the races can be tested before approval exists.
"""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.types.json import Jsonb

from harbor.db import connect
from harbor.identity import blockers
from harbor.revisions import RevisionRefused, _after_revision, build, current, reference, select
from harbor.states import transition
from harbor.worker import work_one
from tests.integration.conftest import seed_status
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import F, ev, payload, response

WM = ("Whitlock & Marsh LLP", "WM-20417")
CV = ("Calder Valley Unified School District", "CVUSD-0042")


def order(po: str, *, customer=WM, qty="2", amount="$108.00", freight: str | None = None) -> tuple[str, dict]:
    """The pasted text and the extraction the stub returns for it. customer=None leaves the buyer unidentified."""
    def p(value, seg, quote=None):
        return F("present", value, [ev(seg, quote or value)])
    name, account = customer or ("Hello,", "Please send:")
    text = (f"{name}\n{'Account: ' + account if customer else account}\nPO Number: {po}\n"
            "Ship to: 200 Wharf Street, Suite 1400, Port Calder, MA 01999\n"
            f"{qty} carton PAP-1001 $54.00 {amount}\n" + (f"Freight {freight}\n" if freight else ""))
    body = payload()
    body["instructions_in_document"] = []
    if customer:
        body["header"]["buyer_name"] = p(name, "a1.l1")
        body["header"]["buyer_account"] = p(account, "a1.l2", f"Account: {account}")
    body["header"]["po_number"] = p(po, "a1.l3", f"PO Number: {po}")
    body["header"]["ship_to"] = p("200 Wharf Street, Suite 1400, Port Calder, MA 01999", "a1.l4")
    blank = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    body["lines"] = [{**blank, "item_code": p("PAP-1001", "a1.l5"), "quantity": p(qty, "a1.l5", f"{qty} carton"),
                      "unit": p("carton", "a1.l5"), "unit_price": p("$54.00", "a1.l5"),
                      "amount": p(amount, "a1.l5")}]
    body["charges"] = [{"label": p("Freight", "a1.l6"), "amount": p(freight, "a1.l6")}] if freight else []
    return text, body


def make(client, settings, store, po: str, **kw) -> str:
    text, body = order(po, **kw)
    case_id = paste(client, text)
    assert work_one(settings, store, stub(response(body)), BUDGET, SNAPSHOT)
    return case_id


def po() -> str:
    return f"WM-{uuid.uuid4().hex[:8].upper()}"


def view(client, case_id) -> dict:
    return client.get(f"/api/cases/{case_id}").json()["case"]


set_status = seed_status


def jobs(settings, case_id) -> list[str]:
    with psycopg.connect(settings.database_url) as conn:
        return [r[0] for r in conn.execute("SELECT kind FROM jobs WHERE case_id = %s ORDER BY id", (case_id,))]


def links(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM case_links WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


def approval_blockers(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn, conn.transaction():
        conn.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,))
        return blockers(conn, case_id, lock=True)


def customer_choice(customer_id="CUS-1001"):
    return {"kind": "customer", "customer_id": customer_id, "reason": "Buyer confirmed by phone",
            "evidence": "call 12-09 10:14"}


# --- repeats ---------------------------------------------------------------------------------------------------------

def test_a_same_content_resend_is_recorded_on_the_logical_case(client, settings, store):
    """AT-14 for a resend with new bytes (DG-04's shape): one logical case, two deliveries, no second validation."""
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number)
    va, vb = view(client, a), view(client, b)
    assert va["status"] == "draft_ready" and vb["status"] == "linked_repeat"
    assert va["identity"]["role"] == "logical" and va["identity"]["blockers"] == []
    assert vb["identity"]["role"] == "repeat" and vb["identity"]["logical_case_id"] == a
    assert vb["identity"]["link"]["kind"] == "repeat_content"
    assert [(d["case_id"], d["kind"]) for d in va["deliveries"]] == [(a, "first"), (b, "first")]
    assert jobs(settings, b) == ["extract"]                       # no validation: it can never be approved
    assert vb["extraction"]["status"] == "draft" and vb["revision"]["number"] == 1   # its provenance stays readable
    [blocker] = vb["identity"]["blockers"]
    assert blocker["other_case_id"] == a                          # the repeat itself can never be approved


def test_identical_bytes_of_a_repeat_case_resolve_to_its_logical_case(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    text, body = order(number)
    text = f"{text}Intake reference {uuid.uuid4()}\n"
    first = client.post("/api/intakes/paste", json={"text": text}, headers={"Idempotency-Key": "k-" + number})
    b = first.json()["case"]["case_id"]
    assert work_one(settings, store, stub(response(body)), BUDGET, SNAPSHOT)
    assert view(client, b)["status"] == "linked_repeat"

    again = client.post("/api/intakes/paste", json={"text": text}, headers={"Idempotency-Key": f"k2-{number}"})
    assert again.status_code == 200 and again.json()["repeat_of"] == b and again.json()["case"]["case_id"] == a
    replay = client.post("/api/intakes/paste", json={"text": text}, headers={"Idempotency-Key": "k-" + number})
    assert replay.json()["replayed"] and replay.json()["case"]["case_id"] == b    # the original answer is kept
    assert [d["kind"] for d in view(client, a)["deliveries"]] == ["first", "first", "repeat_artifact"]


def test_concurrent_uploads_of_the_same_bytes_under_different_keys_make_one_case(client, settings):
    text = f"PO Number: {po()}\n2 carton PAP-1001\nRef {uuid.uuid4()}\n"
    barrier = threading.Barrier(8)

    def send(_):
        barrier.wait()
        return client.post("/api/intakes/paste", json={"text": text}, headers={"Idempotency-Key": str(uuid.uuid4())})
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(send, range(8)))
    assert sorted(r.status_code for r in results) == [200] * 7 + [201]
    [case_id] = {r.json()["case"]["case_id"] for r in results}
    assert len(view(client, case_id)["deliveries"]) == 8 and jobs(settings, case_id) == ["extract"]


# --- amendments, collisions, other customers -------------------------------------------------------------------------

@pytest.mark.parametrize("change", [{"qty": "3", "amount": "$162.00"}, {"freight": "$12.00"}])
def test_changed_content_for_the_same_po_is_a_possible_amendment(client, settings, store, change):
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, **change)
    vb = view(client, b)
    assert vb["status"] == "draft_ready" and vb["identity"]["role"] == "linked"
    assert vb["identity"]["link"]["kind"] == "possible_amendment"
    assert [x["code"] for x in vb["identity"]["blockers"]] == ["POSSIBLE_AMENDMENT"]
    [blocker] = view(client, a)["identity"]["blockers"]           # the logical case is blocked too
    assert (blocker["code"], blocker["other_case_id"]) == ("POSSIBLE_AMENDMENT", b)
    [link] = links(settings, b)
    revs = {c: view(client, c)["revision"]["number"] for c in (a, b)}
    assert revs == {a: 1, b: 1} and link["case_revision_id"] and link["logical_revision_id"]
    assert link["detail"]["comparison"]["differs"] == (["lines"] if "qty" in change else ["charges"])
    assert "validate" in jobs(settings, b)                       # a linked case is still validated for review


def test_a_po_written_differently_is_a_collision_even_with_equal_content(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number.lower())
    vb = view(client, b)
    assert vb["identity"]["link"]["kind"] == "po_collision" and vb["status"] == "draft_ready"
    assert vb["identity"]["link"]["detail"]["comparison"]["differs"] == ["po"]    # only the PO as written differs
    assert [x["code"] for x in view(client, a)["identity"]["blockers"]] == ["PO_MISSING_OR_COLLISION"]


def test_equal_po_numbers_from_different_customers_stay_separate(client, settings, store):
    """AT-15."""
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, customer=CV)
    for case_id in (a, b):
        ident = view(client, case_id)["identity"]
        assert ident["role"] == "logical" and ident["blockers"] == [] and ident["link"] is None


def test_an_unresolved_customer_is_never_linked_by_po_alone(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, customer=None, qty="3", amount="$162.00")
    assert view(client, b)["identity"]["role"] == "none" and links(settings, b) == []
    assert view(client, a)["identity"]["blockers"] == []
    # The reviewer resolves the customer: now the identity exists, and the change is an amendment.
    select(settings.database_url, b, expected_revision=1, actor="okta:r", selection=customer_choice())
    assert view(client, b)["identity"]["link"]["kind"] == "possible_amendment"
    assert [x["other_case_id"] for x in view(client, a)["identity"]["blockers"]] == [b]


def test_a_decision_on_an_older_comparison_does_not_clear_a_newer_one(client, settings, store):
    """The decision path is RC1-761's (tests/integration/test_link_decisions.py). Here: a decision naming other
    revisions than its link compared, or a comparison that is no longer the latest, is refused by the database (and
    with 409 by the API), and the newer comparison keeps blocking."""
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    [old] = links(settings, b)
    raw = ("INSERT INTO case_link_decisions (link_id, case_revision_id, logical_revision_id, decision, actor, reason, "
           "evidence, case_id, logical_case_id, scope, client_request_id, fingerprint) "
           "VALUES (%s, %s, %s, 'dismiss_amendment', 'okta:r', 'not an amendment', '[]', %s, %s, 'harbor', %s, %s)")
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation) as refused:
        conn.execute(raw, (old["id"], old["case_revision_id"], old["case_revision_id"], b, a, "req-fk-0001",
                           "0" * 64))                                 # not the revisions compared
    assert refused.value.diag.constraint_name == "case_link_decisions_current_revisions"   # before the foreign key
    select(settings.database_url, b, expected_revision=1, actor="okta:r", selection=customer_choice())
    new = links(settings, b)[-1]
    assert new["id"] != old["id"] and new["case_revision_id"] != old["case_revision_id"]
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation) as refused:
        conn.execute(raw, (old["id"], old["case_revision_id"], old["logical_revision_id"], b, a, "req-old-0001",
                           "0" * 64))
    assert refused.value.diag.constraint_name == "case_link_decisions_latest_link"
    r = client.post(f"/api/cases/{b}/links/{old['id']}/decision",
                    json={"decision": "dismiss_amendment", "revisions": {"this": 1, "logical": 1},
                          "reason": "not an amendment", "client_request_id": "req-old-0002"})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "STALE_DECISION")
    assert r.json()["error"]["current_link"]["id"] == new["id"]
    assert [x["link_id"] for x in view(client, a)["identity"]["blockers"]] == [new["id"]]


# --- frozen and submitted logical cases ------------------------------------------------------------------------------

def _revisions(settings, case_id) -> int:
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute("SELECT count(*) FROM revisions WHERE case_id = %s", (case_id,)).fetchone()[0]


@pytest.mark.parametrize(("status", "kind"), [("approved", "possible_amendment"),
                                              ("outcome_unknown", "possible_amendment"),
                                              ("submitted", "external_amendment")])
def test_a_change_after_approval_never_touches_the_logical_case(client, settings, store, status, kind):
    number = po()
    a = make(client, settings, store, number)
    set_status(settings, a, status)            # RC1-747/748 will make these transitions
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    link = view(client, b)["identity"]["link"]
    assert link["kind"] == kind and link["detail"]["logical_status"] == status
    assert link["detail"]["logical_frozen"] == (status != "submitted")
    assert [x["code"] for x in view(client, b)["identity"]["blockers"]] == ["POSSIBLE_AMENDMENT"]
    assert view(client, a)["status"] == status and _revisions(settings, a) == 1


def test_a_same_content_resend_after_submission_is_only_a_delivery(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    set_status(settings, a, "submitted")
    b = make(client, settings, store, number)
    assert view(client, b)["status"] == "linked_repeat" and view(client, a)["status"] == "submitted"
    assert len(view(client, a)["deliveries"]) == 2 and _revisions(settings, a) == 1


@pytest.mark.parametrize(("status", "code", "http"), [
    ("approved", "CASE_FROZEN", 409), ("submitting", "CASE_FROZEN", 409), ("outcome_unknown", "CASE_FROZEN", 409),
    ("submitted", "EXTERNAL_AMENDMENT_REQUIRED", 422), ("rejected", "CASE_REJECTED", 409),
    ("submission_rejected", "REOPEN_REQUIRES_PROOF", 409), ("linked_repeat", "CASE_IS_REPEAT", 409)])
def test_the_freeze_refuses_revisions(client, settings, store, status, code, http):
    a = make(client, settings, store, po())
    set_status(settings, a, status)
    with pytest.raises(RevisionRefused) as err:
        select(settings.database_url, a, expected_revision=1, actor="okta:r", selection=customer_choice())
    assert (err.value.status, err.value.code) == (http, code) and _revisions(settings, a) == 1


# --- races -----------------------------------------------------------------------------------------------------------

class Checked(threading.Thread):
    """A thread whose exception fails the test instead of becoming a warning (a deadlock must not pass quietly)."""

    def __init__(self, target, *args):
        super().__init__(target=self._run, args=(target, *args))
        self.error: BaseException | None = None

    def _run(self, target, *args):
        try:
            target(*args)
        except BaseException as exc:  # recorded and re-raised by finish()
            self.error = exc

    def finish(self) -> None:
        self.join(30)
        assert not self.is_alive(), "thread did not finish"
        if self.error is not None:
            raise self.error


def _wait_blocked(thread: Checked) -> None:
    thread.start()
    time.sleep(0.5)
    assert thread.is_alive(), "the second transaction should wait on the identity lock"


def test_an_amendment_waits_for_an_approval_in_flight_and_then_sees_it(client, settings, store):
    """Approval first: it holds the case row and the identity lock; the new case's link waits, then records that the
    logical case is frozen. The approval is never made on a case that a later link would block."""
    number = po()
    a = make(client, settings, store, number)
    text, body = order(number, qty="3", amount="$162.00")
    b = paste(client, text)
    with connect(settings.database_url) as conn:
        with conn.transaction():
            conn.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (a,))
            assert blockers(conn, a, lock=True) == []
            worker = Checked(work_one, settings, store, stub(response(body)), BUDGET, SNAPSHOT)
            _wait_blocked(worker)
            transition(conn, a, "approved", actor="okta:approver", reason="simulated approval")
        worker.finish()
    link = view(client, b)["identity"]["link"]
    assert link["kind"] == "possible_amendment" and link["detail"]["logical_frozen"]
    assert view(client, a)["status"] == "approved"


def test_an_approval_waits_for_a_link_in_flight_and_then_refuses(client, settings, store):
    """Link first: a reviewer resolves the customer on B (making it an amendment of A) and its transaction is still
    open; A's approval waits on the identity lock, then sees the blocker."""
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, customer=None, qty="3", amount="$162.00")
    result: dict = {}

    def approve():
        with connect(settings.database_url) as conn, conn.transaction():
            conn.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (a,))
            result["blockers"] = blockers(conn, a, lock=True)

    with connect(settings.database_url) as conn:
        with conn.transaction():
            conn.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (b,))
            head = current(conn, b)
            built = build(reference(), head["payload"]["draft"], [], [customer_choice()])
            rev = conn.execute(
                "INSERT INTO revisions (case_id, number, parent_id, extraction_result_id, kind, payload, "
                "payload_sha256, source_set, rule_versions, created_by, reason) SELECT case_id, 2, id, "
                "extraction_result_id, 'selection', %s, %s, source_set, rule_versions, 'okta:r', 'call' "
                "FROM revisions WHERE id = %s RETURNING id",
                (Jsonb(built.payload), built.sha256, head["id"])).fetchone()
            _after_revision(conn, b, rev["id"], built.payload, "okta:r")
            approver = Checked(approve)
            _wait_blocked(approver)
        approver.finish()
    assert [x["other_case_id"] for x in result["blockers"]] == [b]


@pytest.mark.parametrize("order", ["a_first", "b_first", "race", "race", "race", "race", "race"])
def test_customer_corrections_on_one_identity_leave_one_logical_case_per_identity(client, settings, store, order):
    """A owns (CUS-1001, PO). A reviewer moves A to another customer while another resolves B's customer to CUS-1001
    for the same PO, with B's content different. In either order, and racing, B ends up the logical case for the PO
    with no blockers and A the logical case for its new identity. b_first takes the promotion path: B is first linked
    to A as an amendment, then takes the identity over when A leaves it."""
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, customer=None, qty="3", amount="$162.00")

    def choose(case_id, customer_id, barrier=None):
        if barrier:
            barrier.wait()
        select(settings.database_url, case_id, expected_revision=1, actor="okta:r",
               selection=customer_choice(customer_id))
    if order == "race":
        barrier = threading.Barrier(2)
        threads = [Checked(choose, a, "CUS-1002", barrier), Checked(choose, b, "CUS-1001", barrier)]
        for t in threads:
            t.start()
        for t in threads:
            t.finish()
    else:
        steps = [(a, "CUS-1002"), (b, "CUS-1001")]
        for case_id, customer_id in steps if order == "a_first" else steps[::-1]:
            choose(case_id, customer_id)
    ia, ib = view(client, a)["identity"], view(client, b)["identity"]
    assert (ia["role"], ia["customer_id"], ia["blockers"]) == ("logical", "CUS-1002", [])
    assert (ib["role"], ib["customer_id"], ib["blockers"]) == ("logical", "CUS-1001", [])
    kinds = [x["kind"] for x in links(settings, b)]
    if order == "b_first":
        assert kinds == ["possible_amendment", "released"]
    elif order == "a_first":
        assert kinds == []
    with psycopg.connect(settings.database_url) as conn:
        owners = conn.execute("SELECT customer_id FROM case_identities WHERE po_normalized = %s AND role = "
                              "'logical' ORDER BY customer_id", (number.lower(),)).fetchall()
    assert owners == [("CUS-1001",), ("CUS-1002",)]


def test_two_workers_finishing_the_same_po_at_once_make_one_logical_case(client, settings, store):
    number = po()
    text, body = order(number)
    cases = [paste(client, text), paste(client, text)]       # distinct bytes (paste adds a reference line)
    threads = [Checked(work_one, settings, store, stub(response(body)), BUDGET, SNAPSHOT) for _ in cases]
    for t in threads:
        t.start()
    for t in threads:
        t.finish()
    roles = sorted(view(client, c)["identity"]["role"] for c in cases)
    assert roles == ["logical", "repeat"]
