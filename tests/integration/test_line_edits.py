"""Adding and removing lines (RC1-763, ADR 0027) against real Postgres and S3: evidence checked against the stored
parse of the case's own original, revisions, reports, exception history, the 409 diff, approval and the command it
pins, amendments, the freeze, and concurrent writers.

Cases are made as production makes them: a paste, then the worker with a stubbed extraction (no model spend)."""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import threading
import uuid

import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.db import connect
from harbor.link_decisions import DecisionRefused, decide
from harbor.revisions import RevisionRefused, revise
from harbor.worker import work_one
from sandbox_erp.contract import OrderPayload
from tests.integration.conftest import SAME_ORIGIN, seed_status
from tests.integration.test_approval import BOTH, ErpLive, body_from, preview, stored_intent
from tests.integration.test_corrections import NOTE, SHIP, count, validate_next, view
from tests.integration.test_link_decisions import latest
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse)
from tests.test_extraction import F, ev, payload, response

ROWS = ("2 box PEN-2001 @ 9.60 = 19.20", "2 carton PAP-1001 @ 54.00 = 108.00", "1 carton PAP-1001 @ 54.00 = 54.00")
VALUES = (("PEN-2001", "2", "box", "9.60", "19.20"), ("PAP-1001", "2", "carton", "54.00", "108.00"),
          ("PAP-1001", "1", "carton", "54.00", "54.00"))


def text_for(po, rows=ROWS, subtotal="181.20"):
    """Header on lines 1-4, item rows from line 5 (segment a1.l5 on), the subtotal last."""
    return "\n".join(["Whitlock & Marsh LLP", "Account: WM-20417", f"PO Number: {po}", f"Ship to: {SHIP}", *rows,
                      f"Subtotal: {subtotal}"]) + "\n"


def extraction(po, read=(0, 1, 2), rows=ROWS, values=VALUES, subtotal="181.20"):
    """What the stubbed extractor returns: only the rows in `read` (a dropped row is simply absent)."""
    def p(value, seg, quote):
        return F("present", value, [ev(seg, quote)])
    body = payload()
    body["instructions_in_document"] = []
    body["header"]["buyer_name"] = p("Whitlock & Marsh LLP", "a1.l1", "Whitlock & Marsh LLP")
    body["header"]["buyer_account"] = p("WM-20417", "a1.l2", "Account: WM-20417")
    body["header"]["po_number"] = p(po, "a1.l3", f"PO Number: {po}")
    body["header"]["ship_to"] = p(SHIP, "a1.l4", f"Ship to: {SHIP}")
    body["header"]["stated_subtotal"] = p(subtotal, f"a1.l{5 + len(rows)}", f"Subtotal: {subtotal}")
    lines = []
    for k in read:
        seg, row = f"a1.l{5 + k}", rows[k]
        blank = {n: F() for n in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
        lines.append({**blank, **{n: p(v, seg, row) for n, v in zip(
            ("item_code", "quantity", "unit", "unit_price", "amount"), values[k], strict=True)}})
    body["lines"] = lines
    return body


def make(client, settings, store, *, read=(0, 1, 2), rows=ROWS, values=VALUES, subtotal="181.20", po=None):
    po = po or f"WM-{uuid.uuid4().hex[:8].upper()}"
    case_id = paste(client, text_for(po, rows, subtotal))
    assert work_one(settings, store, stub(response(extraction(po, read, rows, values, subtotal))), BUDGET, SNAPSHOT)
    return case_id


@pytest.fixture
def editor_settings(settings):
    return dataclasses.replace(settings, dev_roles=BOTH, line_edits=True)


@pytest.fixture
def editor(editor_settings, store):
    return TestClient(create_app(editor_settings, store), headers=SAME_ORIGIN)


def post(client, case_id, revision, corrections):
    return client.post(f"/api/cases/{case_id}/revisions", json={"revision": revision, "corrections": corrections})


def sha(client, case_id):
    return view(client, case_id)["artifacts"][0]["sha256"]


def add_third_row(client, case_id, *, quote_seg="a1.l7", quote=ROWS[2]):
    return {"kind": "add_line", "basis": "transcription", "reason": "extraction dropped the third row",
            "fields": dict(zip(("item_code", "quantity", "unit", "unit_price", "amount"), VALUES[2], strict=True)),
            "evidence": [{"artifact": sha(client, case_id), "segment": quote_seg, "quote": quote}]}


def cancel(line, reason="the buyer cancelled this line by phone"):
    return {"kind": "remove_line", "basis": "instruction", "line": line, "reason": reason, "evidence": NOTE}


def events(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT code, rule, line, event, cause, actor, detail FROM exception_events "
                            "WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


def blockers(client, case_id):
    return {(b["code"], b.get("rule"), b["line"]) for b in view(client, case_id)["blockers"]}


# --- add: a dropped row restored by transcription, through history and approval --------------------------------------

def test_a_dropped_row_restored_by_transcription_clears_the_subtotal_and_is_approved(editor, settings, store):
    case = make(editor, settings, store, read=(0, 1))
    live = ErpLive()
    validate_next(settings, live)
    assert ("TOTAL_MISMATCH", "order.subtotal_arithmetic", None) in blockers(editor, case)

    r = post(editor, case, 1, [add_third_row(editor, case)])
    assert r.status_code == 201, r.text
    out = r.json()["revision"]
    assert (out["number"], out["kind"], out["added_lines"]) == (2, "correction", [{"position": 0, "line": 3}])
    rev = view(editor, case)["revision"]
    [added] = rev["line_edits"]
    assert (added["op"], added["basis"], added["line"], added["actor"]) == ("add", "transcription", 3, "dev:local")
    q = added["fields"]["quantity"]["evidence"][0]
    assert q["segment"] == "a1.l7" and q["source"]["case_id"] == case and q["source"]["position"] == 1
    assert q["source"]["parser_version"]                                      # the parse it was verified against
    assert rev["draft"]["lines"].__len__() == 2                               # the extraction is never rewritten

    validate_next(settings, live)
    v = view(editor, case)
    assert v["validation"]["approvable"] and v["blockers"] == [], v["blockers"]
    [sub] = [h for h in events(settings, case) if h["rule"] == "order.subtotal_arithmetic"][-1:]
    assert (sub["event"], sub["cause"], sub["actor"]) == ("resolved", "correction", "dev:local")
    assert sub["detail"]["why"]["line_edits"] == [{"line": 3, "change": "added", "basis": "transcription",
                                                   "revision": 2}]

    ev_refs = editor.get(f"/api/cases/{case}/evidence").json()["references"]
    mine = [x for x in ev_refs if x["path"].startswith("line_edits")]
    assert mine and all(x["status"] == "resolved" and x["provenance"] == "recorded" for x in mine), mine

    p = preview(editor, case)
    assert [ln["line_ref"] for ln in p["payload"]["lines"]] == ["L1", "L2", "L3"]
    r = editor.post(f"/api/cases/{case}/approve", json=body_from(p))
    assert r.status_code == 201, r.text
    OrderPayload.model_validate(stored_intent(settings, case)["command"])     # the sandbox's contract accepts it


def test_a_transcription_add_is_checked_against_this_cases_stored_parse(editor, settings, store):
    case = make(editor, settings, store, read=(0, 1))
    other = make(editor, settings, store)
    before = count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case)
    for bad, code in ((add_third_row(editor, case, quote_seg="a1.l6"), "EVIDENCE_NOT_VERIFIED"),     # wrong segment
                      ({**add_third_row(editor, case), "fields": {**add_third_row(editor, case)["fields"],
                                                                  "quantity": "3"}}, "EVIDENCE_NOT_VERIFIED"),
                      ({**add_third_row(editor, case), "evidence": [{"artifact": sha(editor, other),
                                                                     "segment": "a1.l7", "quote": ROWS[2]}]},
                       "EVIDENCE_NOT_IN_CASE")):
        r = post(editor, case, 1, [bad])
        assert (r.status_code, r.json()["error"]["code"]) == (422, code), r.text
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == before


def test_line_edits_are_refused_where_the_setting_is_off(client, settings, store):
    case = make(client, settings, store, read=(0, 1))
    r = post(client, case, 1, [{**add_third_row(client, case)}])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "LINE_EDITS_DISABLED")
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == 1


# --- remove: a cancelled line, history, the 409 diff ------------------------------------------------------------------

def test_a_cancelled_line_leaves_the_order_and_its_blockers_are_superseded_by_the_removal(editor, settings, store):
    values = (VALUES[0], ("PAP-1001", "2", "carton", "50.00", "100.00"), VALUES[2])
    rows = (ROWS[0], "2 carton PAP-1001 @ 50.00 = 100.00", ROWS[2])
    case = make(editor, settings, store, rows=rows, values=values, subtotal="173.20")
    live = ErpLive()
    validate_next(settings, live)
    assert ("PRICE_MISMATCH", "line.price", 2) in blockers(editor, case)

    assert post(editor, case, 1, [cancel(2)]).status_code == 201
    validate_next(settings, live)
    v = view(editor, case)
    assert v["validation"]["approvable"] and v["blockers"] == [], v["blockers"]
    assert {w["rule"] for w in v["validation"]["warnings"]} >= {"order.stated_subtotal_obsolete"}
    [price] = [h for h in events(settings, case) if h["rule"] == "line.price" and h["line"] == 2][-1:]
    assert price["event"] == "superseded" and price["cause"] == "correction"
    assert {k: price["detail"][k] for k in ("how", "basis", "revision", "actor")} == {
        "how": "line_removed", "basis": "instruction", "revision": 2, "actor": "dev:local"}
    p = preview(editor, case)
    assert [ln["line_ref"] for ln in p["payload"]["lines"]] == ["L1", "L3"]
    assert p["payload"]["subtotal"] == "73.20"

    # A second reviewer still on revision 1 is told the line went, once, by whom.
    r = post(editor, case, 1, [{"kind": "set_field", "basis": "instruction", "line": 2, "field": "quantity",
                                "value": "1", "reason": "r", "evidence": NOTE}])
    assert r.status_code == 409
    body = r.json()["error"]
    [gone] = [c for c in body["diff"] if c["line"] == 2]
    assert (gone["path"], gone["field"]) == ("lines.2", "line")
    assert gone["after"] == {"status": {"state": "removed", "basis": "instruction", "revision": 2}}
    assert gone["changed_by"] == {"revision": 2, "actor": "dev:local",
                                  "reason": "the buyer cancelled this line by phone"}
    # On the current revision the line is gone for good: its ID is refused, never reused.
    r = post(editor, case, 2, [{"kind": "set_field", "basis": "instruction", "line": 2, "field": "quantity",
                                "value": "1", "reason": "r", "evidence": NOTE}])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "LINE_REMOVED")
    r = post(editor, case, 2, [{"kind": "add_line", "basis": "instruction", "reason": "the buyer re-added it",
                                "fields": {"item_code": "PAP-1001", "quantity": "2", "unit": "carton"},
                                "evidence": NOTE}])
    assert r.json()["revision"]["added_lines"] == [{"position": 0, "line": 4}]


def test_a_hallucinated_row_is_removed_with_the_reviewers_finding_and_the_parse_examined(editor, settings, store):
    """The extractor read the subtotal row as an item. The reviewer quotes what the row says; the server records
    which parse it examined the line's own evidence against."""
    po = f"WM-{uuid.uuid4().hex[:8].upper()}"
    body = extraction(po, read=(0, 1, 2))
    case_text = text_for(po)
    blank = {n: F() for n in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}
    body["lines"].append({**blank, **{n: F("present", v, [ev("a1.l8", "Subtotal: 181.20")])
                                      for n, v in (("description", "Subtotal"), ("quantity", "181.20"))}})
    case = paste(editor, case_text)
    assert work_one(settings, store, stub(response(body)), BUDGET, SNAPSHOT)
    validate_next(settings, ErpLive())
    assert view(editor, case)["validation"]["approvable"] is False
    r = post(editor, case, 1, [{"kind": "remove_line", "basis": "transcription", "line": 4,
                                "reason": "the subtotal row was read as an item",
                                "evidence": [{"artifact": sha(editor, case), "segment": "a1.l8",
                                              "quote": "Subtotal: 181.20"}]}])
    assert (r.status_code, r.json()["error"]["code"]) == (422, "REMOVAL_FINDING_REQUIRED")
    r = post(editor, case, 1, [{"kind": "remove_line", "basis": "transcription", "line": 4,
                                "finding": {"kind": "not_an_item"}, "reason": "the subtotal row was read as an item",
                                "evidence": [{"artifact": sha(editor, case), "segment": "a1.l8",
                                              "quote": "Subtotal: 181.20"}]}])
    assert r.status_code == 201, r.text
    removal = view(editor, case)["revision"]["line_edits"][0]
    assert removal["finding"] == {"kind": "not_an_item"} and removal["evidence"][0]["source"]["case_id"] == case
    diag = removal["diagnostics"]
    assert diag["line_evidence"] == "verified" and diag["shares_segments_with"] == []
    assert {e["parse"]["case_id"] for e in diag["examined"]} == {case}
    validate_next(settings, ErpLive())
    assert view(editor, case)["validation"]["approvable"]


# --- the freeze, amendments, concurrency ------------------------------------------------------------------------------

def test_a_frozen_case_takes_no_line_edit(editor, settings, store):
    case = make(editor, settings, store, read=(0, 1))
    seed_status(settings, case, "approved")
    r = post(editor, case, 1, [add_third_row(editor, case)])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "CASE_FROZEN")


def test_an_amendment_adds_a_line_as_an_instruction_never_as_a_transcription(editor, settings, store):
    po = f"WM-{uuid.uuid4().hex[:8].upper()}"
    logical = make(editor, settings, store, rows=ROWS[:2], values=VALUES[:2], read=(0, 1), subtotal="127.20", po=po)
    later = make(editor, settings, store, po=po)                 # the buyer's resend adds a third row
    link = latest(settings, later)
    assert link["kind"] == "possible_amendment"
    s_quote = {"artifact": sha(editor, later), "segment": "a1.l7", "quote": ROWS[2]}

    def amend(item):
        return decide(settings.database_url, later, link["id"], scope="harbor", actor="dev:local",
                      decision="apply_amendment", revisions={"this": link["this"], "logical": link["logical"]},
                      reason="the resend adds a row", evidence=None, corrections=[item],
                      client_request_id=f"dec-{uuid.uuid4()}", line_edits=True)

    with pytest.raises(DecisionRefused) as err:
        amend({**add_third_row(editor, later), "evidence": [s_quote]})
    assert err.value.code == "AMENDMENT_TRANSCRIPTION"
    status, out = amend({"kind": "add_line", "basis": "instruction", "reason": "the resend adds a row",
                         "fields": {"item_code": "PAP-1001", "quantity": "1", "unit": "carton"},
                         "evidence": [s_quote]})
    assert status == 201 and out["amendment"]["revision"] == 2
    rev = view(editor, logical)["revision"]
    [added] = rev["line_edits"]
    assert (added["basis"], added["line"]) == ("instruction", 3)
    assert added["fields"]["quantity"]["evidence"][0]["source"]["case_id"] == later   # inherited, recorded as such


def test_concurrent_line_edits_one_wins_the_rest_get_the_diff(editor, settings, store):
    case = make(editor, settings, store, read=(0, 1))
    item = add_third_row(editor, case)
    gate, results = threading.Barrier(6), []

    def write():
        gate.wait()
        try:
            results.append(revise(settings.database_url, case, expected_revision=1, actor="okta:r",
                                  corrections=[item], line_edits=True))
        except RevisionRefused as err:
            results.append(err)

    threads = [threading.Thread(target=write) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    won = [r for r in results if isinstance(r, dict)]
    lost = [r for r in results if isinstance(r, RevisionRefused)]
    assert len(won) == 1 and won[0]["added_lines"] == [{"position": 0, "line": 3}]
    assert len(lost) == 5 and {e.code for e in lost} == {"STALE_REVISION"}
    assert all(any(c["path"] == "lines.3" for c in e.detail["diff"]) for e in lost)
    assert count(settings, "SELECT count(*) FROM revisions WHERE case_id = %s", case) == 2
