"""Added and removed lines on the review screen (RC1-769, ADR 0027 section 11): an added line is a row labeled with its
basis and revision, a removed line is struck through with who removed it and why, and neither is hidden or counted
wrongly. A stale writer is shown the removal as a whole line, and a correction prepared for the removed line is held
back until the reviewer removes it.

The line edits are written by an in-process API with line editing enabled (HARBOR_LINE_EDITS=1, this test only). The
screen's own server keeps it off, as every deployment does until this story ships: the screen renders line edits
without needing the flag.
"""

import dataclasses
import os
from pathlib import Path

from fastapi.testclient import TestClient
from playwright.sync_api import expect

from harbor.api.app import create_app
from harbor.storage import ObjectStore
from tests.browser.conftest import ORIGIN, goto_case, settled

NOTE = [{"note": "Buyer, by phone"}]
EDITS = [{"kind": "remove_line", "basis": "instruction", "line": 2, "reason": "The buyer cancelled the pens.",
          "evidence": NOTE},
         {"kind": "add_line", "basis": "instruction", "reason": "The buyer added a carton of 24 lb paper.",
          "fields": {"item_code": "PAP-1002", "quantity": "1", "unit": "carton"}, "evidence": NOTE}]


def shot(page, name: str, selector: str | None = None) -> None:
    """Screenshots for the pull request, only when HARBOR_SCREENSHOTS names a directory."""
    out = os.environ.get("HARBOR_SCREENSHOTS")
    if not out:
        return
    Path(out).mkdir(parents=True, exist_ok=True)
    size = page.viewport_size
    page.set_viewport_size({"width": 2600, "height": 1200})   # the whole lines table, its interpreted columns too
    target = page.locator(selector) if selector else page
    target.screenshot(path=str(Path(out) / f"{name}.png"))
    page.set_viewport_size(size)


def test_added_and_removed_lines_and_a_correction_stranded_by_a_removal(screen, desk, app_settings):
    case = desk.upload_case()
    case_id = case["case_id"]
    page = screen.page
    goto_case(screen, case_id)

    # The reviewer prepares a correction to line 2's quantity on revision 1.
    page.get_by_role("button", name="Correct Quantity on line 2").click()
    page.get_by_role("button", name="Choose a source segment").click()
    page.locator(".pdf-box.pickable[data-segment='a1.p1.l7.c3']").click()
    page.get_by_label("New value").fill("3")
    page.get_by_label("Reason").fill("The document shows 3 boxes.")

    # Meanwhile another reviewer removes line 2 and adds line 3, both by instruction (revision 2).
    on = dataclasses.replace(app_settings, line_edits=True)
    with TestClient(create_app(on, ObjectStore(on)), headers={"Origin": ORIGIN}) as editor:
        r = editor.post(f"/api/cases/{case_id}/revisions", json={"revision": 1, "corrections": EDITS})
        assert r.status_code == 201, r.text
    assert desk.pump() >= 1

    # The save is refused as stale; the diff shows whole lines, not fields going to null.
    page.get_by_role("button", name="Save as a new revision (from revision 1)").click()
    conflict = page.locator(".tray .conflict")
    expect(conflict.get_by_text("someone saved revision 2 first")).to_be_visible()
    removed_entry = conflict.locator("tr.diff-line-removed")
    expect(removed_entry.get_by_text("Line 2 removed (instruction@r2)")).to_be_visible()
    expect(removed_entry.locator("del")).to_have_text("PEN-2001, no quantity box, amount $28.80")
    expect(conflict.locator("tr.diff-line-added").get_by_text("Line 3 added (instruction@r2)")).to_be_visible()
    expect(conflict.locator("tr.diff-line-added")).to_contain_text("PAP-1002, 1 carton")
    expect(conflict.get_by_text("null")).to_have_count(0)
    settled(screen, 2)
    shot(page, "stale-view", ".tray")

    # On revision 2 the correction is held back: it names the removal, and nothing can be applied or saved.
    page.get_by_label("I reviewed these changes and my corrections still apply.").check()
    expect(page.get_by_text("Line 2 was removed in revision 2 (instruction, by dev:local). Remove this correction."))\
        .to_be_visible()
    expect(page.get_by_role("button", name="Apply to revision 2")).to_be_disabled()
    expect(page.get_by_role("button", name="Save as a new revision (from revision 2)")).to_be_disabled()
    # The server refuses that correction too, on the screen's own API with line editing off.
    late = {"kind": "set_field", "basis": "instruction", "field": "quantity", "line": 2, "value": "3",
            "reason": "A second reviewer's reading.", "evidence": NOTE}
    r = desk.api.post(f"/api/cases/{case_id}/revisions", json={"revision": 2, "corrections": [late]})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "LINE_REMOVED")
    page.get_by_role("button", name="Remove correction").click()
    expect(page.locator(".tray-item")).to_have_count(0)

    # The order: line 1 as extracted, line 2 struck through and out of the order, line 3 added by instruction.
    rows = page.locator(".lines-table tbody tr")
    expect(rows).to_have_count(3)
    assert [(rows.nth(i).get_attribute("data-line"), rows.nth(i).get_attribute("data-state")) for i in range(3)] \
        == [("1", "extracted"), ("2", "removed"), ("3", "added")]
    line2 = page.locator(".lines-table tr[data-line='2']")
    expect(line2.get_by_text("Removed: not in order")).to_be_visible()
    expect(line2.locator("del").first).to_have_text("PEN-2001")
    expect(line2.get_by_text("Line 2 was removed in revision 2 (instruction, by dev:local).")).to_be_visible()
    expect(line2.get_by_text("Reason: The buyer cancelled the pens.")).to_be_visible()
    expect(line2.locator("button, a, input, select, [tabindex]")).to_have_count(0)
    expect(page.get_by_role("button", name="Correct Quantity on line 2")).to_have_count(0)
    line3 = page.locator(".lines-table tr[data-line='3']")
    expect(line3.get_by_text("Added: instruction@r2")).to_be_visible()
    expect(line3.get_by_text("Derived (no quote)")).to_be_visible()
    expect(page.get_by_role("button", name="Correct Quantity on line 3")).to_be_visible()

    # Counted nowhere: the payload Harbor would send has lines 1 and 3 only.
    payload = page.locator(".approval-pane .payload tbody tr")
    expect(payload).to_have_count(2)
    expect(payload.nth(0)).to_contain_text("L1")
    expect(payload.nth(1)).to_contain_text("L3")
    expect(page.locator(".approval-pane .payload").get_by_text("PEN-2001")).to_have_count(0)
    shot(page, "order-pane", ".draft-pane")

    # The screen saved nothing: revision 2 is the editor's.
    assert desk.sql("SELECT count(*) FROM revisions WHERE case_id = %s", case_id)[0][0] == 2
    screen.clean(allow=("409 (Conflict)", "422 (Unprocessable"))
