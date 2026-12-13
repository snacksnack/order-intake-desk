"""Record "no requested date" from the review screen (RC1-805, ADR 0036). The PDF says when to deliver but gives no
date, and the stubbed extraction reads none: the date-cue blocker offers the decision next to entering a date. A
transcription quotes the timing line; the screen never puts a date in it. No model call."""

from playwright.sync_api import expect

from tests.browser.conftest import goto_case, settled

TIMING = "Please deliver by end of next week."


def test_a_reviewer_records_no_requested_date_and_the_cue_blocker_clears(screen, desk):
    case = desk.upload_case(quantity_2=True, note=TIMING)      # otherwise clean: the date cue is the only blocker
    blocker = next(b for b in desk.case(case["case_id"])["blockers"] if b["code"] == "REQUESTED_DATE_UNSUPPORTED")
    assert blocker["detail"]["cues"] == 1
    segment = blocker["evidence"][0]["segment"]

    page = screen.page
    goto_case(screen, case["case_id"])
    blockers = page.locator(".blockers-pane")
    expect(blockers.get_by_text("REQUESTED_DATE_UNSUPPORTED")).to_be_visible()
    expect(blockers.get_by_role("button", name="Correct Requested date")).to_be_visible()   # entering a date stays
    approve = page.get_by_role("button", name="Approve", exact=True)
    expect(approve).to_be_disabled()

    blockers.get_by_role("button", name="Record no requested date").click()
    tray = page.locator(".tray")
    expect(tray.get_by_text("Header · Requested date: none requested")).to_be_visible()
    expect(tray.get_by_label("New value")).to_have_count(0)                                  # no date to type
    page.get_by_label("Reason").fill("The buyer gave timing, not a date; the customer confirmed none is required.")
    save = page.get_by_role("button", name="Save as a new revision (from revision 1)")
    expect(save).to_be_disabled()                                   # a transcription needs a quote first
    page.get_by_role("button", name="Choose a source segment").click()
    page.locator(f".pdf-box.pickable[data-segment='{segment}']").click()
    expect(page.locator(f".pdf-box.picked[data-segment='{segment}']")).to_be_visible()
    save.click()

    settled(screen, 2)
    fix = desk.case(case["case_id"])["revision"]["corrections"][0]
    assert (fix["field"], fix["value"], fix["basis"]) == ("requested_date", None, "transcription")
    assert fix["evidence"][0]["segment"] == segment

    assert desk.pump() == 1
    expect(blockers.get_by_text("No blocking exceptions on this revision.")).to_be_visible(timeout=15000)
    expect(page.locator(".draft-pane").get_by_text("Corrected (transcription, r2)")).to_be_visible()
    expect(approve).to_be_enabled()
    screen.clean()
