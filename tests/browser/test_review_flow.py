"""The review screen end to end (RC1-760 exit): correct a missed quantity with evidence chosen from the original,
see "Revalidating" with approval disabled, see the blocker cleared, revalidate, approve, and retry a lost approval
answer with the same request id. No model call: the extraction is stubbed and validation runs when the test pumps."""

import json

from playwright.sync_api import expect

from tests.browser.conftest import goto_case, settled


def test_correct_revalidate_clear_and_approve_with_a_lost_answer_retried(screen, desk):
    case = desk.upload_case()                      # line 2's quantity was missed by extraction: no citation at all
    page = screen.page
    goto_case(screen, case["case_id"])
    blockers = page.locator(".blockers-pane")
    expect(blockers.get_by_text("INVALID_QUANTITY")).to_be_visible()
    approve = page.get_by_role("button", name="Approve", exact=True)
    expect(approve).to_be_disabled()

    # Correct it: a transcription quoting a segment the field never cited.
    page.get_by_role("button", name="Correct Quantity on line 2").click()
    page.get_by_role("button", name="Choose a source segment").click()
    page.locator(".pdf-box.pickable[data-segment='a1.p1.l7.c3']").click()
    expect(page.locator(".pdf-box.picked[data-segment='a1.p1.l7.c3']")).to_be_visible()
    page.get_by_label("New value").fill("3")
    page.get_by_label("Reason").fill("The document shows 3 boxes on line 2.")
    page.get_by_role("button", name="Save as a new revision (from revision 1)").click()

    # Revision 2 exists, its validation has not run: "Revalidating", approval disabled.
    settled(screen, 2)
    expect(page.locator(".status-bar").get_by_text("Revalidating", exact=True)).to_be_visible()
    expect(approve).to_be_disabled()
    assert desk.case(case["case_id"])["revision"]["corrections"][0]["evidence"][0]["segment"] == "a1.p1.l7.c3"

    # The check runs: the blocker clears and its history says how.
    assert desk.pump() == 1
    expect(blockers.get_by_text("No blocking exceptions on this revision.")).to_be_visible(timeout=15000)
    blockers.get_by_text("History: 1 resolved or superseded").click()
    expect(blockers.get_by_text("cause correction")).to_be_visible()
    expect(approve).to_be_enabled()

    # Revalidate: pending again, then fresh facts and a newer report.
    page.get_by_role("button", name="Revalidate").click()
    expect(approve).to_be_disabled()
    expect(page.locator(".status-bar").get_by_text("Revalidating", exact=True)).to_be_visible()
    before = desk.case(case["case_id"])["validation"]["report_id"]
    assert desk.pump() == 1
    report = desk.case(case["case_id"])["validation"]["report_id"]
    assert report > before
    expect(page.locator(".status-bar").get_by_text(f"Report {report},")).to_be_visible(timeout=15000)
    expect(approve).to_be_enabled()

    # Approve, and lose the answer: the server commits, the browser never hears.
    sent = []

    def lose_answer(route):
        sent.append(json.loads(route.request.post_data))
        route.fetch()          # reaches the server, which commits the approval
        route.abort()          # the answer is lost on the way back

    page.route("**/api/cases/*/approve", lose_answer)
    approve.click()
    page.get_by_role("button", name="Confirm approval").click()
    expect(page.get_by_text("The approval could not be confirmed")).to_be_visible()
    page.unroute("**/api/cases/*/approve")
    page.route("**/api/cases/*/approve", lambda route: (sent.append(json.loads(route.request.post_data)),
                                                        route.continue_()))
    page.get_by_role("button", name="Retry the same approval").click()
    expect(page.get_by_text("(this request was already recorded)")).to_be_visible()
    expect(page.locator(".approved").get_by_text("pending")).to_be_visible()

    assert len(sent) == 2 and sent[0] == sent[1]                 # the same request, the same client_request_id
    view = desk.case(case["case_id"])
    assert sent[0] == {"revision": 2, "report_id": report, "payload_sha256": sent[0]["payload_sha256"],
                       "client_request_id": sent[0]["client_request_id"]}
    assert view["status"] == "approved"
    approvals = desk.sql("SELECT count(*) FROM approvals WHERE case_id = %s", case["case_id"])[0][0]
    intents = desk.sql("SELECT count(*) FROM submission_intents WHERE case_id = %s", case["case_id"])[0][0]
    assert (approvals, intents) == (1, 1)
    expect(page.locator(".status-bar").get_by_text("Status: approved")).to_be_visible()
    screen.clean(allow=("Failed to load resource: net::ERR_FAILED",))
