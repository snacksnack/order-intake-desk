"""Deciding amendments, PO collisions and now-equal repeats (RC1-761, ADR 0024; PRD IN-07, AP-05, section 5.4,
AT-14/15) against real Postgres and S3, and the sandbox ERP for the submission race.

Cases are made the way production makes them: a paste, then the worker with a stubbed extraction (no model spend).
Races are held at named points (hooks) and the waiting side is observed blocked on a lock in pg_stat_activity, so each
interleaving is the one the test names, not a timing accident.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import random
import threading
import time
import uuid

import psycopg
import pytest

from harbor.approval import ApprovalRefused, approve
from harbor.db import connect
from harbor.hashing import sha256_json
from harbor.identity import CLOSED, blockers, normalize_po
from harbor.link_decisions import DecisionRefused, decide
from harbor.rejection import RejectionRefused
from harbor.rejection import reject as reject_now
from harbor.revisions import RevisionRefused, revise
from harbor.states import transition
from harbor.worker import work_one
from tests.integration.conftest import seed_status
from tests.integration.test_approval import (  # noqa: F401
    approvable,
    approver_settings,
    body_from,
    case,
    client,
    confirmation,
    counts,
    preview,
)
from tests.integration.test_corrections import NOTE, Live, drain
from tests.integration.test_corrections import order as two_line_order
from tests.integration.test_corrections import text_for as two_line_text
from tests.integration.test_identity import Checked, links, make, po, view
from tests.integration.test_reject import held_reject, q, wait_for_lock_waiter
from tests.integration.test_sandbox_erp import http, sandbox  # noqa: F401
from tests.integration.test_submit_worker import approve as approve_for_submission  # noqa: F401
from tests.integration.test_submit_worker import erp, fresh_dataset, run  # noqa: F401
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401
from tests.test_extraction import F, ev, response

REASON = "Customer confirmed the change by phone"


# --- helpers ----------------------------------------------------------------------------------------------------------

def rid() -> str:
    return f"dec-{uuid.uuid4()}"


def latest(settings, case_id) -> dict:
    """The case's latest link, with the revision numbers it compared."""
    return q(settings, "SELECT l.*, rs.number AS this, rl.number AS logical FROM case_links l "
                       "LEFT JOIN revisions rs ON rs.id = l.case_revision_id "
                       "LEFT JOIN revisions rl ON rl.id = l.logical_revision_id "
                       "WHERE l.case_id = %s ORDER BY l.id DESC LIMIT 1", case_id)[0]


def body(settings, case_id, decision, *, link=None, reason=REASON, evidence=None, corrections=None, request_id=None,
         revisions=None) -> tuple[int, dict]:
    link = link or latest(settings, case_id)
    return link["id"], {"decision": decision, "revisions": revisions or {"this": link["this"],
                                                                         "logical": link["logical"]},
                        "reason": reason, "evidence": evidence, "corrections": corrections,
                        "client_request_id": request_id or rid()}


def post(client, settings, case_id, decision, **kw):
    link_id, b = body(settings, case_id, decision, **kw)
    return client.post(f"/api/cases/{case_id}/links/{link_id}/decision", json=b)


def call(settings, case_id, decision, hook=None, **kw):
    """The decision called directly (threads and hooks); returns (status, body) or raises DecisionRefused."""
    link_id, b = body(settings, case_id, decision, **kw)
    return decide(settings.database_url, case_id, link_id, scope="harbor", actor="dev:local", decision=b["decision"],
                  revisions=b["revisions"], reason=b["reason"], evidence=b["evidence"], corrections=b["corrections"],
                  client_request_id=b["client_request_id"], hook=hook)


def status(settings, case_id) -> str:
    return q(settings, "SELECT status FROM cases WHERE id = %s", case_id)[0]["status"]


def ident(settings, case_id) -> dict:
    return q(settings, "SELECT * FROM case_identities WHERE case_id = %s", case_id)[0]


def snapshot(settings, *case_ids) -> dict:
    """Everything a refused or rolled-back decision must leave unchanged."""
    out = {}
    for c in case_ids:
        out[c] = {"status": status(settings, c), "identity": ident(settings, c),
                  "events": q(settings, "SELECT count(*) AS n FROM case_events WHERE case_id = %s", c)[0]["n"],
                  "revisions": q(settings, "SELECT count(*) AS n FROM revisions WHERE case_id = %s", c)[0]["n"],
                  "links": q(settings, "SELECT count(*) AS n FROM case_links WHERE case_id = %s", c)[0]["n"],
                  "jobs": q(settings, "SELECT count(*) AS n FROM jobs WHERE case_id = %s", c)[0]["n"],
                  "decisions": q(settings, "SELECT count(*) AS n FROM case_link_decisions WHERE case_id = %s "
                                           "OR logical_case_id = %s", c, c)[0]["n"],
                  "inherited": q(settings, "SELECT count(*) AS n FROM case_inherited_sources WHERE case_id = %s",
                                 c)[0]["n"]}
    return out


def sha(client, case_id) -> str:
    return view(client, case_id)["artifacts"][0]["sha256"]


def quote(client, case_id, segment, text) -> dict:
    return {"artifact": sha(client, case_id), "segment": segment, "quote": text}


def qty_instruction(client, source_case, qty="3", line=1, segment="a1.l5") -> dict:
    """An amendment item: the later delivery asks for another quantity (an instruction supported by its original)."""
    return {"kind": "set_field", "basis": "instruction", "line": line, "field": "quantity", "value": qty,
            "reason": "the later delivery asks for this quantity",
            "evidence": [quote(client, source_case, segment, f"{qty} carton")]}


def pair(client, settings, store, **later) -> tuple[str, str]:
    """A logical case and a later delivery of the same PO with changed content (a possible amendment)."""
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number, **({"qty": "3", "amount": "$162.00"} | later))
    return a, b


def held(fn, point):
    """Run fn(hook) on a thread that stops at `point` until the returned gate is set."""
    gate, reached, out = threading.Event(), threading.Event(), {}

    def hook(p):
        if p == point and not reached.is_set():
            reached.set()
            assert gate.wait(30)

    def go():
        try:
            out["result"] = fn(hook)
        except BaseException as exc:  # recorded for the test
            out["error"] = exc

    t = threading.Thread(target=go)
    t.start()
    assert reached.wait(30), out.get("error")
    return t, gate, out


def attempt(fn) -> tuple[Checked, dict]:
    """Run fn on a checked thread; a refusal's code lands in the result, anything else fails the test."""
    out: dict = {}

    def go():
        try:
            out["result"] = fn()
        except (DecisionRefused, RevisionRefused, RejectionRefused, ApprovalRefused) as exc:
            out["code"] = exc.code
            out["detail"] = getattr(exc, "detail", None)

    t = Checked(go)
    t.start()
    return t, out


def race(settings, first, point, second) -> tuple[dict, dict]:
    """`first` holds at `point`; `second` starts and is seen waiting on a lock; then `first` commits."""
    t, gate, out1 = held(first, point)
    s, out2 = attempt(second)
    wait_for_lock_waiter(settings)
    gate.set()
    t.join(30)
    s.finish()
    assert "error" not in out1, out1.get("error")
    return out1, out2


def requested_date(value="2026-12-20") -> dict:
    return {"kind": "set_field", "basis": "instruction", "field": "requested_date", "value": value,
            "reason": "buyer asked for this date", "evidence": NOTE}


# --- exit 1: apply or dismiss an amendment; the secondary closes either way -------------------------------------------

def test_an_applied_amendment_is_an_evidenced_revision_on_the_logical_case_and_closes_the_secondary(client, settings,
                                                                                                   store):
    a, b = pair(client, settings, store)
    assert [x["code"] for x in view(client, a)["identity"]["blockers"]] == ["POSSIBLE_AMENDMENT"]
    r = post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)])
    assert r.status_code == 201, r.text
    out = r.json()
    assert (out["outcome"], out["case_status"], out["replayed"]) == ("apply_amendment", "linked_closed", False)
    assert out["amendment"]["revision"] == 2 and out["amendment"]["validation_job"]
    assert out["logical_case"] == {"id": a, "status": "draft_ready", "revision": 2}

    va, vb = view(client, a), view(client, b)
    assert va["revision"]["kind"] == "amendment" and va["revision"]["number"] == 2
    corr = va["revision"]["corrections"][0]
    assert (corr["basis"], corr["field"], corr["value"], corr["actor"]) == ("instruction", "quantity", "3", "dev:local")
    assert va["identity"]["blockers"] == [] and va["identity"]["role"] == "logical"
    [d] = va["identity"]["decided_secondaries"]
    assert (d["decision"], d["case_id"], d["applied_as"], d["revisions"]) == (
        "apply_amendment", b, 2, {"this": 1, "logical": 1})
    assert vb["status"] == "linked_closed" and vb["identity"]["role"] == "closed"
    assert vb["identity"]["logical_case_id"] == a and vb["identity"]["decision"]["applied_as"] == 2

    # Provenance: the S artifact and the segment the amendment cites, tied to the decision and the revision.
    [inh] = q(settings, "SELECT * FROM case_inherited_sources WHERE case_id = %s", a)
    rev = q(settings, "SELECT id, source_set, link_decision_id FROM revisions WHERE case_id = %s AND number = 2", a)[0]
    assert (str(inh["source_case_id"]), inh["segments"], inh["revision_id"]) == (b, ["a1.l5"], rev["id"])
    assert inh["decision_id"] == rev["link_decision_id"] == d["id"]
    [prov] = rev["source_set"]["amendment_sources"]
    assert prov["case_id"] == b and prov["decision_id"] == d["id"]
    assert prov["artifacts"] == [{"artifact_sha256": sha(client, b), "position": 1,
                                  "parser_version": inh["parser_version"], "segments": ["a1.l5"]}]
    events = q(settings, "SELECT from_status, to_status, actor, ref FROM case_events WHERE case_id = %s ORDER BY id", b)
    assert (events[-1]["from_status"], events[-1]["to_status"]) == ("draft_ready", "linked_closed")
    assert events[-1]["ref"]["decision_id"] == d["id"] and events[-1]["actor"] == "dev:local"


def test_the_amendment_revision_feeds_exception_history(client, settings, store):
    a, b = pair(client, settings, store)
    drain(settings, Live())
    assert post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)]).status_code == 201
    drain(settings, Live())
    runs = q(settings, "SELECT h.trigger, r.number FROM exception_history_runs h JOIN revisions r "
                       "ON r.id = h.revision_id WHERE h.case_id = %s ORDER BY h.report_id", a)
    assert [(r["trigger"], r["number"]) for r in runs] == [("first", 1), ("revision", 2)]


def test_a_dismissed_amendment_closes_the_secondary_and_leaves_the_logical_case_untouched(client, settings, store):
    a, b = pair(client, settings, store)
    before = snapshot(settings, a)[a]
    r = post(client, settings, b, "dismiss_amendment", reason="Duplicate draft the buyer sent by mistake")
    assert r.status_code == 201, r.text
    assert r.json()["case_status"] == "linked_closed" and r.json()["amendment"] is None
    after = snapshot(settings, a)[a]
    assert {k: v for k, v in after.items() if k != "decisions"} == {k: v for k, v in before.items()
                                                                    if k != "decisions"}
    assert view(client, a)["identity"]["blockers"] == []
    assert status(settings, b) == "linked_closed" and ident(settings, b)["role"] == "closed"
    # S's validation was still queued: it runs, and its report is inert (no history) now S is closed.
    drain(settings, Live())
    assert q(settings, "SELECT count(*) AS n FROM validation_reports WHERE case_id = %s", b)[0]["n"] == 1
    assert q(settings, "SELECT count(*) AS n FROM exception_history_runs WHERE case_id = %s", b)[0]["n"] == 0
    # A dismissal grants nothing: L cannot cite S's original afterwards.
    instr = qty_instruction(client, b)
    r = client.post(f"/api/cases/{a}/revisions", json={"revision": 1, "corrections": [instr]})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "EVIDENCE_NOT_IN_CASE")


@pytest.mark.parametrize("frozen, code, http", [("approved", "CASE_FROZEN", 409),
                                                ("outcome_unknown", "CASE_FROZEN", 409),
                                                ("submitted", "EXTERNAL_AMENDMENT_REQUIRED", 422)])
def test_apply_reads_the_logical_cases_current_status_not_the_links(client, settings, store, frozen, code, http):
    """The link was recorded while L was draft_ready (possible_amendment). L then moved on without a new revision: the
    old link still names L's current revision, and apply is refused by L's status now. Dismissal is still allowed."""
    a, b = pair(client, settings, store)
    assert latest(settings, b)["kind"] == "possible_amendment"
    seed_status(settings, a, frozen)
    before = snapshot(settings, a, b)
    r = post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)])
    assert (r.status_code, r.json()["error"]["code"]) == (http, code)
    assert snapshot(settings, a, b) == before
    if frozen == "submitted":
        r = post(client, settings, b, "refer_external", reason="Sent to the account manager for the ERP change")
        assert r.status_code == 201 and r.json()["next"].startswith("The order was submitted")
    else:
        assert post(client, settings, b, "refer_external").json()["error"]["code"] == "DECISION_NOT_ALLOWED"
        assert post(client, settings, b, "dismiss_amendment").status_code == 201
    assert status(settings, b) == "linked_closed" and status(settings, a) == frozen


def test_an_external_amendment_is_referred_or_dismissed_never_applied(client, settings, store):
    number = po()
    a = make(client, settings, store, number)
    seed_status(settings, a, "submitted")
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    assert latest(settings, b)["kind"] == "external_amendment"
    r = post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "EXTERNAL_AMENDMENT_REQUIRED")
    assert post(client, settings, b, "close_repeat").json()["error"]["code"] == "DECISION_NOT_ALLOWED"
    r = post(client, settings, b, "refer_external")
    assert r.status_code == 201 and status(settings, b) == "linked_closed" and status(settings, a) == "submitted"
    assert r.json()["inherited_sources"] == [] and snapshot(settings, a)[a]["inherited"] == 0   # referral grants none


# --- the source-versus-instruction boundary ---------------------------------------------------------------------------

def test_an_amendment_cannot_erase_the_logical_cases_own_arithmetic_failure(client, settings, store):
    """L's document says 2 x $54.00 = $100.00 (TOTAL_MISMATCH on its source view). S says 3 x $54.00 = $162.00. A
    transcription from S would rewrite what L's document says and make the arithmetic reconcile: refused, in the
    amendment and in any later correction. Applied as instructions, S changes the order, and L's own arithmetic
    failure stays."""
    number = po()
    a2 = make(client, settings, store, number, amount="$100.00")
    b2 = make(client, settings, store, number, qty="3", amount="$162.00")
    drain(settings, Live())
    assert ("TOTAL_MISMATCH", 1) in {(x["code"], x.get("line")) for x in view(client, a2)["blockers"]}

    transcribe = [{"kind": "set_field", "basis": "transcription", "line": 1, "field": "quantity", "value": "3",
                   "reason": "S says 3", "evidence": [quote(client, b2, "a1.l5", "3 carton")]},
                  {"kind": "set_field", "basis": "transcription", "line": 1, "field": "amount", "value": "$162.00",
                   "reason": "S says 162", "evidence": [quote(client, b2, "a1.l5", "$162.00")]}]
    before = snapshot(settings, a2, b2)
    r = post(client, settings, b2, "apply_amendment", corrections=transcribe)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "AMENDMENT_TRANSCRIPTION")
    assert snapshot(settings, a2, b2) == before

    assert post(client, settings, b2, "apply_amendment", corrections=[qty_instruction(client, b2)]).status_code == 201
    drain(settings, Live())
    va = view(client, a2)
    assert va["validation"]["revision"] == 2 and va["revision"]["kind"] == "amendment"
    assert ("TOTAL_MISMATCH", 1) in {(x["code"], x.get("line")) for x in va["blockers"]}   # L's document still says 100
    rev = q(settings, "SELECT payload FROM revisions WHERE case_id = %s AND number = 2", a2)[0]["payload"]
    assert not [c for c in rev["corrections"] if c["basis"] == "transcription"]

    # Later corrections: S's original is now citable by L, for an instruction, never for a transcription.
    late = {**transcribe[1], "reason": "try again"}
    r = client.post(f"/api/cases/{a2}/revisions", json={"revision": 2, "corrections": [late]})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "TRANSCRIPTION_NEEDS_OWN_SOURCE")
    ok = {**requested_date(), "evidence": [quote(client, b2, "a1.l5", "3 carton PAP-1001")]}
    r = client.post(f"/api/cases/{a2}/revisions", json={"revision": 2, "corrections": [ok]})
    assert r.status_code == 201, r.text
    # The provenance travels with every later revision, so each one can be rebuilt from its recorded sources.
    later = q(settings, "SELECT source_set FROM revisions WHERE case_id = %s AND number = 3", a2)[0]["source_set"]
    assert [p["case_id"] for p in later["amendment_sources"]] == [b2]


def test_amendment_evidence_rules(client, settings, store):
    a, b = pair(client, settings, store)
    other = make(client, settings, store, po())
    before = snapshot(settings, a, b)
    note_only = {**qty_instruction(client, b), "evidence": NOTE}
    r = post(client, settings, b, "apply_amendment", corrections=[note_only])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "AMENDMENT_EVIDENCE_REQUIRED")
    own_only = {**qty_instruction(client, b), "evidence": [quote(client, a, "a1.l5", "2 carton")]}
    assert post(client, settings, b, "apply_amendment", corrections=[own_only]).json()["error"]["code"] == \
        "AMENDMENT_EVIDENCE_REQUIRED"
    third = {**qty_instruction(client, b), "evidence": [quote(client, b, "a1.l5", "3 carton"),
                                                        quote(client, other, "a1.l5", "2 carton")]}
    assert post(client, settings, b, "apply_amendment", corrections=[third]).json()["error"]["code"] == \
        "EVIDENCE_NOT_IN_CASE"
    wrong = {**qty_instruction(client, b), "evidence": [quote(client, b, "a1.l5", "7 carton")]}
    assert post(client, settings, b, "apply_amendment", corrections=[wrong]).json()["error"]["code"] == \
        "EVIDENCE_NOT_VERIFIED"
    new_po = {"kind": "set_field", "basis": "instruction", "field": "po_number", "value": "WM-SOMETHING-ELSE",
              "reason": "x", "evidence": [quote(client, b, "a1.l3", "PO Number")]}
    assert post(client, settings, b, "apply_amendment", corrections=[new_po]).json()["error"]["code"] == \
        "AMENDMENT_CHANGES_IDENTITY"
    assert post(client, settings, b, "apply_amendment").json()["error"]["code"] == "BAD_CORRECTION"
    assert post(client, settings, b, "dismiss_amendment", corrections=[qty_instruction(client, b)]).json()[
        "error"]["code"] == "CORRECTIONS_NOT_EXPECTED"
    assert snapshot(settings, a, b) == before


def test_a_failed_amendment_leaves_no_decision_no_closed_secondary_and_no_inherited_source(client, settings, store):
    """Rollback: the decision row, the secondary's close and the revision are written, then the transaction fails.
    Nothing survives, and S's original is not citable by L."""
    a, b = pair(client, settings, store)
    before = snapshot(settings, a, b)
    for point in ("decide_decision_written", "decide_revision_written", "decide_before_commit"):
        def boom(p, point=point):
            if p == point:
                raise RuntimeError(f"injected failure at {p}")
        with pytest.raises(RuntimeError):
            call(settings, b, "apply_amendment", hook=boom, corrections=[qty_instruction(client, b)])
        assert snapshot(settings, a, b) == before, point
    r = client.post(f"/api/cases/{a}/revisions", json={"revision": 1, "corrections": [qty_instruction(client, b)]})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "EVIDENCE_NOT_IN_CASE")
    assert post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)]).status_code == 201


# --- exit 2: confirm or reject a PO collision -------------------------------------------------------------------------

def collision(client, settings, store, **later) -> tuple[str, str, str]:
    number = po()
    a = make(client, settings, store, number)
    b = make(client, settings, store, number.lower(), **later)
    assert latest(settings, b)["kind"] == "po_collision"
    return a, b, number


def test_a_confirmed_collision_with_equal_content_ends_as_a_repeat(client, settings, store):
    a, b, _ = collision(client, settings, store)
    assert post(client, settings, b, "confirm_same_po").json()["error"]["code"] == "EVIDENCE_REQUIRED"
    r = post(client, settings, b, "confirm_same_po", evidence=[{"note": "Buyer: lower case is the same PO"}])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["case_status"] == "linked_repeat" and out["replacement_link"]["kind"] == "repeat_content"
    assert out["replacement_link"]["revisions"] == {"this": 1, "logical": 1}
    new = latest(settings, b)
    assert new["confirms_decision_id"] == out["decision"]["id"] and new["detail"]["same_po_ruling"] == \
        out["decision"]["id"]
    assert ident(settings, b)["role"] == "repeat" and view(client, a)["identity"]["blockers"] == []
    # The recorded terms keep their extracted spelling and hash; the compared terms carry their own hash.
    this, logical = new["detail"]["this"], new["detail"]["logical"]
    assert this["terms_sha256"] == sha256_json(this["terms"]) != logical["terms_sha256"]
    assert this["compared"]["terms_sha256"] == sha256_json(this["compared"]["terms"]) == logical["terms_sha256"]


def test_a_confirmed_collision_with_changed_content_stays_open_and_blocking_until_its_own_decision(client, settings,
                                                                                                    store):
    a, b, number = collision(client, settings, store, qty="3", amount="$162.00")
    r = post(client, settings, b, "confirm_same_po", evidence=[{"note": "Buyer: same PO"}])
    assert r.status_code == 201, r.text
    assert r.json()["case_status"] == "draft_ready" and r.json()["replacement_link"]["kind"] == "possible_amendment"
    assert [x["code"] for x in view(client, a)["identity"]["blockers"]] == ["POSSIBLE_AMENDMENT"]
    # A confirmation grants nothing: L cannot cite S's original.
    cite = {**requested_date(), "evidence": [quote(client, b, "a1.l5", "3 carton")]}
    r = client.post(f"/api/cases/{a}/revisions", json={"revision": 1, "corrections": [cite]})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "EVIDENCE_NOT_IN_CASE")
    # The ruling binds this pair and these strings: a new revision of S is compared by content, not flagged again.
    assert client.post(f"/api/cases/{b}/revisions", json={"revision": 1, "corrections": [requested_date()]}
                       ).status_code == 201
    assert latest(settings, b)["kind"] == "possible_amendment"
    # Changing S's PO string invalidates the ruling: a collision again.
    respell = {"kind": "set_field", "basis": "instruction", "field": "po_number",
               "value": "\uff37" + number.lower()[1:],     # a fullwidth W: another spelling, the same under NFKC
               "reason": "buyer's system spells it this way", "evidence": NOTE}
    assert client.post(f"/api/cases/{b}/revisions", json={"revision": 2, "corrections": [respell]}).status_code == 201
    assert latest(settings, b)["kind"] == "po_collision"


def test_a_confirmation_replays_after_its_replacement_link_was_decided(client, settings, store):
    """The secondary now has two decisions (the confirmation, then the amendment's dismissal); replaying the first
    request still returns the first decision."""
    a, b, _ = collision(client, settings, store, qty="3", amount="$162.00")
    request_id = rid()
    link = latest(settings, b)
    first = post(client, settings, b, "confirm_same_po", evidence=[{"note": "same PO"}], request_id=request_id)
    assert first.status_code == 201
    assert post(client, settings, b, "dismiss_amendment").status_code == 201
    again = post(client, settings, b, "confirm_same_po", evidence=[{"note": "same PO"}], request_id=request_id,
                 link=link)
    assert again.status_code == 200 and again.json()["decision"] == first.json()["decision"]
    assert again.json()["case_status"] == "linked_closed"            # what the case is now; the decision is the same


def test_a_rejected_collision_closes_the_secondary_and_a_third_case_needs_its_own_decision(client, settings, store):
    a, b, number = collision(client, settings, store)
    r = post(client, settings, b, "reject_same_po", evidence=[{"note": "Buyer: two different orders"}])
    assert r.status_code == 201, r.text
    assert r.json()["case_status"] == "linked_closed" and "told apart" in r.json()["next"]
    assert status(settings, a) == "draft_ready" and view(client, a)["identity"]["blockers"] == []
    c = make(client, settings, store, number.lower())             # S's string again, in a third case
    link = latest(settings, c)
    assert link["kind"] == "po_collision"                         # not an alias: reviewed again
    [prec] = link["detail"]["precedents"]
    assert (prec["decision"], prec["case_id"]) == ("reject_same_po", b)


def test_a_confirmed_collision_classifies_against_the_logical_cases_current_status(client, settings, store):
    a, b, _ = collision(client, settings, store, qty="3", amount="$162.00")
    seed_status(settings, a, "submitted")                         # no new revision of L
    r = post(client, settings, b, "confirm_same_po", evidence=[{"note": "same PO"}])
    assert r.status_code == 201 and r.json()["replacement_link"]["kind"] == "external_amendment"
    assert latest(settings, b)["detail"]["logical_status"] == "submitted"


# --- now-equal repeats ------------------------------------------------------------------------------------------------

def test_a_secondary_left_equal_by_a_correction_is_closed_only_by_close_repeat(client, settings, store):
    a, b = pair(client, settings, store)
    equalize = [{"kind": "set_field", "basis": "instruction", "line": 1, "field": f, "value": v, "reason": "buyer",
                 "evidence": NOTE} for f, v in (("quantity", "3"), ("amount", "$162.00"))]
    assert client.post(f"/api/cases/{a}/revisions", json={"revision": 1, "corrections": equalize}).status_code == 201
    assert latest(settings, b)["kind"] == "repeat_content" and status(settings, b) == "draft_ready"
    assert post(client, settings, b, "dismiss_amendment").json()["error"]["code"] == "DECISION_NOT_ALLOWED"
    r = post(client, settings, b, "close_repeat", reason="Same order as the corrected logical case")
    assert r.status_code == 201 and r.json()["case_status"] == "linked_repeat"
    assert ident(settings, b)["role"] == "repeat"


# --- exit 3: two named revisions; stale decisions get 409 -------------------------------------------------------------

def test_a_decision_must_name_the_current_comparison(client, settings, store):
    a, b = pair(client, settings, store)
    old = latest(settings, b)
    r = post(client, settings, b, "dismiss_amendment", revisions={"this": 1, "logical": 2})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "STALE_DECISION")
    assert client.post(f"/api/cases/{a}/revisions", json={"revision": 1, "corrections": [requested_date()]}
                       ).status_code == 201                       # L moves: a newer comparison for S
    before = snapshot(settings, a, b)
    r = post(client, settings, b, "dismiss_amendment", link=old)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "STALE_DECISION")
    assert r.json()["error"]["current_link"]["revisions"] == {"this": 1, "logical": 2}
    assert snapshot(settings, a, b) == before
    assert post(client, settings, b, "dismiss_amendment").status_code == 201
    r = post(client, settings, b, "dismiss_amendment", link=latest(settings, b))
    assert (r.status_code, r.json()["error"]["code"]) == (409, "LINK_DECIDED")


def test_shape_and_role_refusals_write_nothing(client, settings, store):
    a, b = pair(client, settings, store)
    before = snapshot(settings, a, b)
    assert post(client, settings, b, "dismiss_amendment", reason="x").json()["error"]["code"] == "REASON_REQUIRED"
    assert post(client, settings, b, "merge").json()["error"]["code"] == "UNKNOWN_DECISION"
    assert post(client, settings, b, "dismiss_amendment", revisions={"this": 1}).json()["error"]["code"] == \
        "INVALID_REQUEST"
    assert post(client, settings, b, "dismiss_amendment", request_id="short").json()["error"]["code"] == \
        "CLIENT_REQUEST_ID_REQUIRED"
    r = client.post(f"/api/cases/{b}/links/999999999/decision", json=body(settings, b, "dismiss_amendment")[1])
    assert r.status_code == 404
    r = client.post(f"/api/cases/{a}/links/{latest(settings, b)['id']}/decision",
                    json=body(settings, b, "dismiss_amendment")[1])
    assert r.status_code == 404                                   # the link belongs to S, not L
    with pytest.raises(DecisionRefused) as refused:
        link_id, b_ = body(settings, b, "dismiss_amendment")
        decide(settings.database_url, b, link_id, scope="harbor", actor="service:worker", decision="dismiss_amendment",
               revisions=b_["revisions"], reason=REASON, client_request_id=rid())
    assert refused.value.code == "PERSON_REQUIRED"
    with pytest.raises(DecisionRefused) as refused:
        link_id, b_ = body(settings, b, "dismiss_amendment")
        decide(settings.database_url, b, link_id, scope="other", actor="dev:local", decision="dismiss_amendment",
               revisions=b_["revisions"], reason=REASON, client_request_id=rid())
    assert refused.value.code == "NOT_FOUND"
    assert snapshot(settings, a, b) == before


# --- idempotency: replays, concurrent retries, lost responses ---------------------------------------------------------

def test_an_exact_replay_returns_the_original_result_and_another_body_is_refused(client, settings, store):
    a, b = pair(client, settings, store)
    request_id = rid()
    first = post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)],
                 request_id=request_id)
    assert first.status_code == 201
    link = latest(settings, b)
    assert link["id"] == first.json()["decision"]["link_id"]
    again = post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)],
                 request_id=request_id, link=link)                # a lost response: the same request again
    assert again.status_code == 200 and again.json()["replayed"]
    assert {k: v for k, v in again.json().items() if k != "replayed"} == \
        {k: v for k, v in first.json().items() if k != "replayed"}
    other = post(client, settings, b, "dismiss_amendment", request_id=request_id, link=link)
    assert (other.status_code, other.json()["error"]["code"]) == (409, "REQUEST_ID_REUSED")
    assert q(settings, "SELECT count(*) AS n FROM revisions WHERE case_id = %s", a)[0]["n"] == 2


def test_a_concurrent_retry_waits_for_the_first_and_replays_it(client, settings, store):
    a, b = pair(client, settings, store)
    request_id = rid()
    items = [qty_instruction(client, b)]
    out1, out2 = race(settings,
                      lambda hook: call(settings, b, "apply_amendment", hook=hook, corrections=items,
                                        request_id=request_id),
                      "decide_before_commit",
                      lambda: call(settings, b, "apply_amendment", corrections=items, request_id=request_id))
    assert out1["result"][0] == 201 and out2["result"][0] == 200 and out2["result"][1]["replayed"]
    assert out2["result"][1]["decision"]["id"] == out1["result"][1]["decision"]["id"]
    assert q(settings, "SELECT count(*) AS n FROM case_link_decisions WHERE case_id = %s", b)[0]["n"] == 1


def test_two_reviewers_on_one_link_one_decides_the_other_is_told(client, settings, store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: call(settings, b, "dismiss_amendment", hook=hook),
                      "decide_before_commit",
                      lambda: call(settings, b, "apply_amendment", corrections=[qty_instruction(client, b)]))
    assert out1["result"][0] == 201 and out2["code"] == "LINK_DECIDED"
    assert q(settings, "SELECT count(*) AS n FROM revisions WHERE case_id = %s", a)[0]["n"] == 1


def test_amendments_from_two_secondaries_the_second_is_stale(client, settings, store):
    number = po()
    make(client, settings, store, number)
    b = make(client, settings, store, number, qty="3", amount="$162.00")
    c = make(client, settings, store, number, qty="4", amount="$216.00")
    out1, out2 = race(settings,
                      lambda hook: call(settings, b, "apply_amendment", hook=hook,
                                        corrections=[qty_instruction(client, b)]),
                      "decide_before_commit",
                      lambda: call(settings, c, "apply_amendment",
                                   corrections=[qty_instruction(client, c, qty="4")]))
    assert out1["result"][0] == 201 and out2["code"] == "STALE_DECISION"
    assert latest(settings, c)["logical"] == 2                    # c was compared again with the amendment


# --- races: decision vs approval of the logical case ------------------------------------------------------------------

def later_two_line(client, settings, store, case_id, *, qty="3", po_text=None) -> str:
    """A later delivery of the approval fixture's PO (two lines), with line 2's quantity changed."""
    number = po_text or view(client, case_id)["identity"]["po_original"]
    q2 = f"{qty} carton PAP-1001 @ 50.00"
    text = two_line_text(number).replace("2 carton PAP-1001 @ 50.00", q2)
    b = two_line_order(number)
    b["lines"][1]["quantity"] = F("present", qty, [ev("a1.l6", q2)])
    case_id = paste(client, text)
    assert work_one(settings, store, stub(response(b)), BUDGET, SNAPSHOT)
    return case_id


def approval_ready_with_secondary(client, settings, store, case_id) -> tuple[str, dict]:
    approvable(client, settings, case_id)
    s = later_two_line(client, settings, store, case_id)
    assert latest(settings, s)["kind"] == "possible_amendment" and latest(settings, s)["logical"] == 3
    return s, body_from(preview(client, case_id))


def approve_call(settings, case_id, b, hook=None):
    return approve(settings.database_url, case_id, scope="harbor", actor="dev:local", confirmation=confirmation(b),
                   hook=hook)


def test_race_a_dismissal_first_unblocks_the_approval_waiting_on_it(client, settings, store, case):
    a = case
    s, b = approval_ready_with_secondary(client, settings, store, a)
    out1, out2 = race(settings, lambda hook: call(settings, s, "dismiss_amendment", hook=hook),
                      "decide_before_commit", lambda: approve_call(settings, a, b))
    assert out1["result"][0] == 201 and out2["result"][0] == 201
    assert status(settings, a) == "approved" and counts(settings, a)["intents"] == 1


def test_race_an_amendment_first_makes_the_waiting_approval_stale(client, settings, store, case):
    a = case
    s, b = approval_ready_with_secondary(client, settings, store, a)
    items = [qty_instruction(client, s, line=2, segment="a1.l6")]
    out1, out2 = race(settings, lambda hook: call(settings, s, "apply_amendment", hook=hook, corrections=items),
                      "decide_before_commit", lambda: approve_call(settings, a, b))
    assert out1["result"][0] == 201 and out2["code"] in ("STALE_REVISION", "NOT_READY")
    assert counts(settings, a)["intents"] == 0 and status(settings, a) == "draft_ready"


def test_race_an_approval_holding_the_logical_case_is_waited_for_by_close_repeat(client, settings, store):
    """Approval stand-in (the identity protocol: case row, then the key, then the blockers) holds L; close_repeat on
    an equal secondary waits for it, then closes S. L stays approved, untouched."""
    a, b = pair(client, settings, store)
    equalize = [{"kind": "set_field", "basis": "instruction", "line": 1, "field": f, "value": v, "reason": "buyer",
                 "evidence": NOTE} for f, v in (("quantity", "3"), ("amount", "$162.00"))]
    assert client.post(f"/api/cases/{a}/revisions", json={"revision": 1, "corrections": equalize}).status_code == 201
    with connect(settings.database_url) as conn:
        with conn.transaction():
            conn.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (a,))
            assert blockers(conn, a, lock=True) == []
            t, out = attempt(lambda: call(settings, b, "close_repeat"))
            wait_for_lock_waiter(settings)
            transition(conn, a, "approved", actor="okta:approver", reason="simulated approval")
        t.finish()
    assert out["result"][0] == 201 and status(settings, b) == "linked_repeat" and status(settings, a) == "approved"


# --- races: decision vs corrections on either case --------------------------------------------------------------------

def test_race_a_correction_on_the_logical_case_first_makes_the_decision_stale(client, settings, store):
    a, b = pair(client, settings, store)
    link_id, _ = body(settings, b, "dismiss_amendment")
    out1, out2 = race(settings, lambda hook: revise(settings.database_url, a, expected_revision=1, actor="okta:c",
                                                    corrections=[requested_date()], hook=hook),
                      "revise_before_commit",
                      lambda: call(settings, b, "dismiss_amendment", link=latest(settings, b)))
    assert out1["result"]["number"] == 2 and out2["code"] == "STALE_DECISION"
    assert status(settings, b) == "draft_ready" and latest(settings, b)["id"] != link_id


def test_race_an_amendment_first_makes_the_correction_on_the_logical_case_stale(client, settings, store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: call(settings, b, "apply_amendment", hook=hook,
                                                  corrections=[qty_instruction(client, b)]),
                      "decide_before_commit",
                      lambda: revise(settings.database_url, a, expected_revision=1, actor="okta:c",
                                     corrections=[requested_date()]))
    assert out1["result"][0] == 201 and out2["code"] == "STALE_REVISION"


def test_race_a_dismissal_first_lets_the_correction_on_the_logical_case_through_without_recomparing(client, settings,
                                                                                                    store):
    a, b = pair(client, settings, store)
    n_links = len(links(settings, b))
    out1, out2 = race(settings, lambda hook: call(settings, b, "dismiss_amendment", hook=hook),
                      "decide_before_commit",
                      lambda: revise(settings.database_url, a, expected_revision=1, actor="okta:c",
                                     corrections=[requested_date()]))
    assert out1["result"][0] == 201 and out2["result"]["number"] == 2
    assert len(links(settings, b)) == n_links                     # a closed secondary is not compared again


def test_race_a_correction_on_the_secondary_first_makes_the_decision_stale(client, settings, store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: revise(settings.database_url, b, expected_revision=1, actor="okta:c",
                                                    corrections=[requested_date()], hook=hook),
                      "revise_before_commit",
                      lambda: call(settings, b, "dismiss_amendment", link=latest(settings, b)))
    assert out1["result"]["number"] == 2 and out2["code"] == "STALE_DECISION"


def test_race_a_decision_first_refuses_the_correction_on_the_secondary(client, settings, store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: call(settings, b, "dismiss_amendment", hook=hook),
                      "decide_before_commit",
                      lambda: revise(settings.database_url, b, expected_revision=1, actor="okta:c",
                                     corrections=[requested_date()]))
    assert out1["result"][0] == 201 and out2["code"] == "CASE_LINK_CLOSED"
    assert q(settings, "SELECT count(*) AS n FROM revisions WHERE case_id = %s", b)[0]["n"] == 1


# --- races: decision vs rejection of either case ----------------------------------------------------------------------

def test_race_a_rejection_of_the_logical_case_first_promotes_the_secondary_and_the_decision_is_stale(client, settings,
                                                                                                   store):
    a, b = pair(client, settings, store)
    link = latest(settings, b)
    t, gate, out = held_reject(settings, a, 1, "reject_before_commit")
    s, out2 = attempt(lambda: call(settings, b, "dismiss_amendment", link=link))
    wait_for_lock_waiter(settings)
    gate.set()
    t.join(30)
    s.finish()
    assert out["result"][0] == 201 and out2["code"] == "STALE_DECISION"
    assert ident(settings, b)["role"] == "logical" and status(settings, b) == "draft_ready"


def test_race_an_amendment_first_makes_the_rejection_of_the_logical_case_stale(client, settings, store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: call(settings, b, "apply_amendment", hook=hook,
                                                  corrections=[qty_instruction(client, b)]),
                      "decide_before_commit",
                      lambda: reject_now(settings.database_url, a, scope="harbor", actor="dev:local", revision=1,
                                         reason="Customer withdrew it", client_request_id=rid()))
    assert out1["result"][0] == 201 and out2["code"] == "STALE_REVISION"
    assert status(settings, a) == "draft_ready"


def test_race_a_dismissal_first_then_the_logical_case_is_rejected_and_the_secondary_stays_closed(client, settings,
                                                                                                 store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: call(settings, b, "dismiss_amendment", hook=hook),
                      "decide_before_commit",
                      lambda: reject_now(settings.database_url, a, scope="harbor", actor="dev:local", revision=1,
                                         reason="Customer withdrew it", client_request_id=rid()))
    assert out1["result"][0] == 201 and out2["result"][0] == 201
    assert out2["result"][1]["rejection"]["identity"]["promoted_case_id"] is None
    assert status(settings, b) == "linked_closed" and ident(settings, b)["role"] == "closed"


def test_race_a_rejection_of_the_secondary_first_makes_the_decision_stale(client, settings, store):
    a, b = pair(client, settings, store)
    link = latest(settings, b)
    t, gate, out = held_reject(settings, b, 1, "reject_before_commit")
    s, out2 = attempt(lambda: call(settings, b, "dismiss_amendment", link=link))
    wait_for_lock_waiter(settings)
    gate.set()
    t.join(30)
    s.finish()
    assert out["result"][0] == 201 and out2["code"] == "STALE_DECISION"
    assert status(settings, b) == "rejected"


def test_race_a_decision_first_makes_the_rejection_of_the_secondary_refuse(client, settings, store):
    a, b = pair(client, settings, store)
    out1, out2 = race(settings, lambda hook: call(settings, b, "dismiss_amendment", hook=hook),
                      "decide_before_commit",
                      lambda: reject_now(settings.database_url, b, scope="harbor", actor="dev:local", revision=1,
                                         reason="Customer withdrew it", client_request_id=rid()))
    assert out1["result"][0] == 201 and out2["code"] == "NOT_REJECTABLE"


# --- races: the logical case becomes submitted without a new revision -------------------------------------------------

def test_race_submission_confirmed_first_makes_apply_external_and_confirm_classify_external(
        client, settings, store, sandbox, erp, case):
    a = case
    approve_for_submission(client, settings, a, erp)
    amend = later_two_line(client, settings, store, a)
    number = view(client, a)["identity"]["po_original"]
    coll = later_two_line(client, settings, store, a, qty="2", po_text=number.lower())
    assert latest(settings, amend)["kind"] == "possible_amendment" and latest(settings, amend)["detail"][
        "logical_frozen"]
    assert latest(settings, coll)["kind"] == "po_collision"
    items = [qty_instruction(client, amend, line=2, segment="a1.l6")]
    r = post(client, settings, amend, "apply_amendment", corrections=items)
    assert r.json()["error"]["code"] == "CASE_FROZEN"             # approved: frozen

    out1, out2 = race(settings, lambda hook: run(settings, erp, hook), "confirm_decided",
                      lambda: call(settings, amend, "apply_amendment", corrections=items))
    assert status(settings, a) == "submitted" and out2["code"] == "EXTERNAL_AMENDMENT_REQUIRED"
    assert latest(settings, amend)["kind"] == "possible_amendment"   # the old link, L's revision unchanged
    r = post(client, settings, coll, "confirm_same_po", evidence=[{"note": "same PO"}])
    assert r.status_code == 201 and r.json()["replacement_link"]["kind"] == "external_amendment"
    assert latest(settings, coll)["detail"]["logical_status"] == "submitted"
    assert post(client, settings, amend, "refer_external").status_code == 201


# --- what the database enforces ---------------------------------------------------------------------------------------

RAW = ("INSERT INTO case_link_decisions (link_id, case_revision_id, logical_revision_id, decision, actor, reason, "
       "evidence, case_id, logical_case_id, scope, client_request_id, fingerprint) "
       "VALUES (%s, %s, %s, %s, 'okta:r', 'a reason', '[]', %s, %s, 'harbor', %s, %s) RETURNING id")


def raw(conn, link, decision):
    return conn.execute(RAW, (link["id"], link["case_revision_id"], link["logical_revision_id"], decision,
                              link["case_id"], link["logical_case_id"], rid(), "0" * 64)).fetchone()[0]


def refused_by(settings, constraint, fn):
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation) as err:
        with conn.transaction():
            fn(conn)
    assert err.value.diag.constraint_name == constraint


def test_the_database_refuses_decisions_that_are_not_carried_out_or_not_allowed(client, settings, store):
    a, b = pair(client, settings, store)
    link = latest(settings, b)
    refused_by(settings, "case_link_decisions_allowed", lambda c: raw(c, link, "confirm_same_po"))
    refused_by(settings, "case_link_decisions_allowed", lambda c: raw(c, link, "refer_external"))   # L not submitted
    refused_by(settings, "case_link_decisions_closed", lambda c: raw(c, link, "dismiss_amendment"))  # S never closed

    def applied_without_revision(c):
        raw(c, link, "apply_amendment")
        c.execute("UPDATE case_identities SET role = 'closed' WHERE case_id = %s", (b,))
        c.execute("SELECT set_config('harbor.transition', %s, true)",
                  (f'{{"case_id": "{b}", "from": "draft_ready", "to": "linked_closed", "actor": "okta:r"}}',))
        c.execute("UPDATE cases SET status = 'linked_closed' WHERE id = %s", (b,))
    refused_by(settings, "case_link_decisions_applied", applied_without_revision)

    def closed_without_decision(c):
        c.execute("UPDATE case_identities SET role = 'closed' WHERE case_id = %s", (b,))
        transition(c, b, "linked_closed", actor="okta:r", reason="no decision")
    refused_by(settings, "cases_linked_closed_decided", closed_without_decision)


def test_the_database_refuses_a_confirmation_without_its_exact_replacement_comparison(client, settings, store):
    a, b, _ = collision(client, settings, store, qty="3", amount="$162.00")
    link = latest(settings, b)
    refused_by(settings, "case_link_decisions_confirmed", lambda c: raw(c, link, "confirm_same_po"))

    def replacement(kind, detail, revs=None):
        def go(c):
            d = raw(c, link, "confirm_same_po")
            cr, lr = revs or (link["case_revision_id"], link["logical_revision_id"])
            c.execute("INSERT INTO case_links (case_id, logical_case_id, kind, case_revision_id, logical_revision_id, "
                      "detail, created_by, confirms_decision_id) VALUES (%s, %s, %s, %s, %s, %s, 'okta:r', %s)",
                      (b, a, kind, cr, lr, psycopg.types.json.Jsonb(detail), d))
        return go
    ok = {"logical_status": "draft_ready", "comparison": {"repeat": False}}
    # an arbitrary newer link: claims a repeat, but S stays open
    refused_by(settings, "case_link_decisions_confirmed",
               replacement("repeat_content", {"logical_status": "draft_ready", "comparison": {"repeat": True}}))
    # a kind that disagrees with its own comparison
    refused_by(settings, "case_link_decisions_confirmed",
               replacement("possible_amendment", {**ok, "comparison": {"repeat": True}}))
    # classified against a status the logical case does not have
    refused_by(settings, "case_link_decisions_confirmed",
               replacement("external_amendment", {**ok, "logical_status": "submitted"}))
    # the exact replacement comparison satisfies the guard
    with psycopg.connect(settings.database_url) as conn:
        with conn.transaction():
            replacement("possible_amendment", ok)(conn)
    assert latest(settings, b)["confirms_decision_id"] is not None


def test_the_database_binds_amendment_revisions_and_inherited_sources_to_an_apply_decision(client, settings, store):
    a, b = pair(client, settings, store)
    assert post(client, settings, b, "dismiss_amendment").status_code == 201
    d = q(settings, "SELECT * FROM case_link_decisions WHERE case_id = %s", b)[0]
    head = q(settings, "SELECT * FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1", a)[0]

    def amendment_from_dismissal(c):
        c.execute("INSERT INTO revisions (case_id, number, parent_id, extraction_result_id, kind, payload, "
                  "payload_sha256, source_set, rule_versions, created_by, link_decision_id) "
                  "SELECT case_id, number + 1, id, extraction_result_id, 'amendment', payload, payload_sha256, "
                  "source_set, rule_versions, 'okta:r', %s FROM revisions WHERE id = %s", (d["id"], head["id"]))
    refused_by(settings, "revisions_amendment_parent", amendment_from_dismissal)

    def source_from_dismissal(c):
        c.execute("INSERT INTO case_inherited_sources (case_id, source_case_id, decision_id, revision_id, position, "
                  "artifact_sha256, parser_version, segments) SELECT %s, %s, %s, %s, pd.position, ca.artifact_sha256, "
                  "pd.parser_version, ARRAY['a1.l5'] FROM parsed_documents pd JOIN case_artifacts ca "
                  "ON ca.case_id = pd.case_id AND ca.position = pd.position WHERE pd.case_id = %s",
                  (a, b, d["id"], head["id"], b))
    refused_by(settings, "case_inherited_sources_applied", source_from_dismissal)

    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO revisions (case_id, number, parent_id, extraction_result_id, kind, payload, "
                     "payload_sha256, source_set, rule_versions, created_by) SELECT case_id, number + 1, id, "
                     "extraction_result_id, 'amendment', payload, payload_sha256, source_set, rule_versions, 'okta:r' "
                     "FROM revisions WHERE id = %s", (head["id"],))
    for sql in ("UPDATE case_link_decisions SET reason = 'changed' WHERE id = %s",
                "DELETE FROM case_link_decisions WHERE id = %s"):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.Error):
            conn.execute(sql, (d["id"],))
    with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            transition(conn, b, "draft_ready", actor="okta:r", reason="reopen")   # nothing leaves linked_closed


def test_inherited_sources_are_append_only(client, settings, store):
    a, b = pair(client, settings, store)
    assert post(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)]).status_code == 201
    for sql in ("UPDATE case_inherited_sources SET segments = ARRAY['x'] WHERE case_id = %s",
                "DELETE FROM case_inherited_sources WHERE case_id = %s"):
        with psycopg.connect(settings.database_url) as conn, pytest.raises(psycopg.Error):
            conn.execute(sql, (a,))


# --- measured: free races ---------------------------------------------------------------------------------------------

ROUNDS = 20


def test_free_races_of_decisions_corrections_and_rejections_keep_every_invariant(client, settings, store):
    """Measured (RC1-761, ADR 0024): ROUNDS rounds. Each has a logical case L and two amendments S1, S2 of its PO, and
    releases five transactions together through a barrier, each after a jitter of 0-60 ms so the order varies from
    round to round: apply S1's amendment, dismiss S2, correct L, correct S2, reject S2. The delays are seeded; thread
    scheduling around them is not, so the tally can shift a little between runs. Every round: no deadlock and no
    unexpected error, every outcome one the protocol allows, one logical case per PO, every open case the logical case
    or linked to it, every closed secondary carrying the decision that closed it, every apply with exactly one
    amendment revision and its inherited sources, and no open secondary whose latest link carries a decision."""
    tally: dict[str, int] = {}
    rng = random.Random(761)
    for _ in range(ROUNDS):
        for k, v in _free_round(client, settings, store, rng).items():
            tally[f"{k}:{v}"] = tally.get(f"{k}:{v}", 0) + 1
    print("free-race outcomes", sorted(tally.items()))
    allowed = {"apply_s1": {"201", "STALE_DECISION"}, "dismiss_s2": {"201", "STALE_DECISION", "LINK_DECIDED"},
               "correct_l": {"201", "STALE_REVISION"}, "correct_s2": {"201", "CASE_LINK_CLOSED", "CASE_REJECTED"},
               "reject_s2": {"201", "STALE_REVISION", "NOT_REJECTABLE"}}
    for key in tally:
        name, outcome = key.split(":")
        assert outcome in allowed[name], key
    assert sum(v for k, v in tally.items() if k.startswith("apply_s1:")) == ROUNDS


def _free_round(client, settings, store, rng: random.Random) -> dict:
    number = po()
    a = make(client, settings, store, number)
    s1 = make(client, settings, store, number, qty="3", amount="$162.00")
    s2 = make(client, settings, store, number, qty="4", amount="$216.00")
    l1, l2 = latest(settings, s1), latest(settings, s2)
    items = [qty_instruction(client, s1)]
    barrier = threading.Barrier(5)
    out: dict = {}
    jobs = {
        "apply_s1": lambda: call(settings, s1, "apply_amendment", corrections=items, link=l1),
        "dismiss_s2": lambda: call(settings, s2, "dismiss_amendment", link=l2),
        "correct_l": lambda: revise(settings.database_url, a, expected_revision=1, actor="okta:c",
                                    corrections=[requested_date()]),
        "correct_s2": lambda: revise(settings.database_url, s2, expected_revision=1, actor="okta:c",
                                     corrections=[requested_date("2026-12-21")]),
        "reject_s2": lambda: reject_now(settings.database_url, s2, scope="harbor", actor="dev:local", revision=1,
                                        reason="Customer withdrew it", client_request_id=rid()),
    }

    delays = {name: rng.uniform(0, 0.06) for name in jobs}

    def go(name, fn):
        barrier.wait(10)
        time.sleep(delays[name])
        try:
            r = fn()
            out[name] = str(r[0]) if isinstance(r, tuple) else "201"
        except (DecisionRefused, RevisionRefused, RejectionRefused) as exc:
            out[name] = exc.code

    threads = [Checked(go, n, f) for n, f in jobs.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.finish()
    _invariants(settings, number, a, [s1, s2])
    return out


def _invariants(settings, number, a, secondaries) -> None:
    rows = q(settings, "SELECT ci.case_id, ci.role, ci.logical_case_id, c.status FROM case_identities ci "
                       "JOIN cases c ON c.id = ci.case_id WHERE ci.po_normalized = %s", normalize_po(number))
    logical = [r for r in rows if r["role"] == "logical"]
    assert len(logical) <= 1
    open_rows = [r for r in rows if r["status"] not in CLOSED]
    if open_rows:
        [owner] = logical
        for r in open_rows:
            assert r["role"] == "logical" or (r["role"] == "linked" and r["logical_case_id"] == owner["case_id"])
    for r in rows:
        if r["status"] == "linked_closed":
            assert r["role"] == "closed"
            assert q(settings, "SELECT count(*) AS n FROM case_link_decisions WHERE case_id = %s AND decision IN "
                               "('apply_amendment', 'dismiss_amendment', 'refer_external', 'reject_same_po')",
                     r["case_id"])[0]["n"] == 1
        if r["status"] == "rejected":
            assert r["role"] == "released"
        if r["status"] == "draft_ready" and r["role"] == "linked":
            link = latest(settings, r["case_id"])
            assert not q(settings, "SELECT 1 FROM case_link_decisions WHERE link_id = %s", link["id"])
    for d in q(settings, "SELECT id FROM case_link_decisions WHERE decision = 'apply_amendment' "
                         "AND case_id = ANY(%s::uuid[])", [str(s) for s in secondaries]):
        assert q(settings, "SELECT count(*) AS n FROM revisions WHERE link_decision_id = %s", d["id"])[0]["n"] == 1
        assert q(settings, "SELECT count(*) AS n FROM case_inherited_sources WHERE decision_id = %s",
                 d["id"])[0]["n"] >= 1
