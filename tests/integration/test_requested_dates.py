"""Requested dates end to end (RC1-801, ADR 0036): the worker scans the parse for delivery timing and stores it in
revision 1; a missing date then blocks; a reviewer records that no date was requested; later revisions keep the scan."""

import uuid

from harbor.dates import CUE_VERSION
from harbor.db import connect
from harbor.worker import work_one
from tests.integration.test_corrections import Live, order, post, text_for, validate_next, view
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import response

TIMING = "Please deliver by end of next week"


def payloads(settings, case_id):
    with connect(settings.database_url) as conn:
        return [r["payload"] for r in conn.execute("SELECT payload FROM revisions WHERE case_id = %s ORDER BY number",
                                                    (case_id,)).fetchall()]


def date_blocker(case):
    return [b for b in case["blockers"] if b["code"] == "REQUESTED_DATE_UNSUPPORTED"]


def test_stated_timing_the_model_did_not_read_blocks_until_a_reviewer_decides(client, settings, store):
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, f"{text_for(po)}{TIMING}\n")
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)   # requested_date: missing
    [first] = payloads(settings, case_id)
    assert first["date_cues"] == {"version": CUE_VERSION,
                                  "cues": [{"evidence": [{"segment": "a1.l7", "quote": TIMING}]}]}
    live = Live()
    validate_next(settings, live)
    assert len(date_blocker(view(client, case_id))) == 1

    r = post(client, case_id, 1, [{"kind": "set_field", "basis": "instruction", "field": "requested_date",
                                   "value": None, "reason": "Buyer confirmed any day next week is fine",
                                   "evidence": [{"note": "J. Marsh by phone"}]}])
    assert r.status_code == 201, r.text
    validate_next(settings, live)
    after = view(client, case_id)
    assert after["validation"]["revision"] == 2 and date_blocker(after) == []
    second = payloads(settings, case_id)[1]
    assert second["date_cues"] == first["date_cues"]
    assert second["corrections"][0]["value"] is None


def test_no_stated_timing_means_no_blocker(client, settings, store):
    po = f"WM-{uuid.uuid4().hex[:8]}"
    case_id = paste(client, text_for(po))
    assert work_one(settings, store, stub(response(order(po))), BUDGET, SNAPSHOT)
    assert payloads(settings, case_id)[0]["date_cues"] == {"version": CUE_VERSION, "cues": []}
    validate_next(settings, Live())
    assert date_blocker(view(client, case_id)) == []
