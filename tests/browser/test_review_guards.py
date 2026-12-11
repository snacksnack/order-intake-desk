"""What the review screen refuses or labels (RC1-760): a viewer reads but cannot act; a stale correction shows the
diff and resubmits only after review; an unresolved reference is never shown as source-confirmed (IN-06); bytes
that do not match their SHA-256 are never displayed."""

import re

import httpx
from playwright.sync_api import expect

from tests.browser.conftest import VIEWER_ORIGIN, corrupt_segment, goto_case, settled
from tests.browser.docs import make_pdf


def test_a_viewer_reads_the_case_and_its_original_but_has_no_controls(viewer_screen, desk):
    case = desk.upload_case()
    page = viewer_screen.page
    goto_case(viewer_screen, case["case_id"])
    expect(page.locator(".blockers-pane").get_by_text("INVALID_QUANTITY")).to_be_visible()
    for name in ("Approve", "Revalidate", "Save as a new revision"):
        expect(page.get_by_role("button", name=name)).to_have_count(0)
    expect(page.get_by_role("button", name="Correct", exact=False)).to_have_count(0)
    expect(page.locator(".tray")).to_have_count(0)
    page.get_by_role("button", name="Item code on line 1: show source").click()
    page.wait_for_selector(".pdf-page[data-painted='true']", timeout=15000)
    expect(page.locator(".pdf-box.evidence[data-segment='ev-a1.p1.l6.c1']")).to_be_visible()
    # The server refuses the writes too, whatever the page shows (AT-18).
    with httpx.Client(base_url=VIEWER_ORIGIN, headers={"Origin": VIEWER_ORIGIN}) as c:
        r = c.post(f"/api/cases/{case['case_id']}/revisions", json={"revision": 1, "corrections": []})
        assert r.status_code == 403
        assert c.post(f"/api/cases/{case['case_id']}/revalidate", json={"revision": 1}).status_code == 403
    viewer_screen.clean()


def test_a_stale_correction_shows_the_diff_and_applies_only_after_review(screen, desk):
    case = desk.upload_case()
    page = screen.page
    goto_case(screen, case["case_id"])
    page.get_by_role("button", name="Correct Quantity on line 2").click()
    page.get_by_role("button", name="Choose a source segment").click()
    page.locator(".pdf-box.pickable[data-segment='a1.p1.l7.c3']").click()
    page.get_by_label("New value").fill("3")
    page.get_by_label("Reason").fill("The document shows 3 boxes.")

    # Meanwhile another reviewer saves revision 2 (the customer confirmed 4 by phone).
    other = {"kind": "set_field", "basis": "instruction", "field": "quantity", "line": 2, "value": "4",
             "reason": "Customer confirmed 4 by phone.", "evidence": [{"note": "Phone call 12-10 09:40"}]}
    r = desk.api.post(f"/api/cases/{case['case_id']}/revisions", json={"revision": 1, "corrections": [other]})
    assert r.status_code == 201

    page.get_by_role("button", name="Save as a new revision (from revision 1)").click()
    conflict = page.locator(".conflict")
    expect(conflict.get_by_text("someone saved revision 2 first")).to_be_visible()
    expect(conflict.get_by_text("Customer confirmed 4 by phone.")).to_be_visible()
    expect(page.locator(".tray-item")).to_have_count(1)                  # the tray survived
    apply = page.get_by_role("button", name="Apply to revision 2")
    expect(apply).to_be_disabled()                                       # not before review
    assert desk.sql("SELECT count(*) FROM revisions WHERE case_id = %s", case["case_id"])[0][0] == 2
    page.get_by_label("I reviewed these changes and my corrections still apply.").check()
    apply.click()
    settled(screen, 3)
    expect(page.locator(".tray-item")).to_have_count(0)
    rev = desk.case(case["case_id"])["revision"]
    assert rev["number"] == 3 and {c["basis"] for c in rev["corrections"]} == {"transcription", "instruction"}
    screen.clean(allow=("409 (Conflict)",))


def test_apply_waits_until_the_screen_shows_the_revision_it_names(screen, desk):
    """RC1-770: a click on "Apply to revision 2" before the reload after the refusal landed saved nothing. The reload
    is held here, so the click can only come first."""
    case = desk.upload_case()
    page = screen.page
    goto_case(screen, case["case_id"])
    page.get_by_role("button", name="Correct Quantity on line 2").click()
    page.get_by_role("button", name="Choose a source segment").click()
    page.locator(".pdf-box.pickable[data-segment='a1.p1.l7.c3']").click()
    page.get_by_label("New value").fill("3")
    page.get_by_label("Reason").fill("The document shows 3 boxes.")
    other = {"kind": "set_field", "basis": "instruction", "field": "quantity", "line": 2, "value": "4",
             "reason": "Customer confirmed 4 by phone.", "evidence": [{"note": "Phone call 12-10 09:40"}]}
    assert desk.api.post(f"/api/cases/{case['case_id']}/revisions",
                         json={"revision": 1, "corrections": [other]}).status_code == 201

    held = []
    case_read = re.compile(rf".*/api/cases/{case['case_id']}$")
    page.route(case_read, lambda route: held.append(route) if route.request.method == "GET" else route.continue_())
    page.get_by_role("button", name="Save as a new revision (from revision 1)").click()
    expect(page.locator(".conflict").get_by_text("someone saved revision 2 first")).to_be_visible()
    page.get_by_label("I reviewed these changes and my corrections still apply.").check()
    apply = page.get_by_role("button", name="Apply to revision 2")
    expect(page.locator("main.case-screen")).to_have_attribute("data-revision", "1")   # the reload is held
    expect(apply).to_be_disabled()
    expect(page.get_by_text("Loading revision 2...")).to_be_visible()

    assert held
    for route in held:
        route.continue_()
    page.unroute(case_read)
    expect(apply).to_be_enabled()
    apply.click()
    settled(screen, 3)
    assert desk.case(case["case_id"])["revision"]["number"] == 3
    screen.clean(allow=("409 (Conflict)",))


def test_a_second_click_while_the_original_downloads_joins_that_download(screen, desk):
    """RC1-770: a second click minted a second link; the second copy of the bytes replaced the first while pdf.js was
    still opening it, pdf.js refused, and the throw took the whole screen down. The download is held here, so the
    second click always lands while it is in flight."""
    case = desk.upload_case()
    page = screen.page
    held = []
    page.route("http://127.0.0.1:57070/**", held.append)
    goto_case(screen, case["case_id"])
    page.get_by_role("button", name="Correct Quantity on line 2").click()
    expect(page.get_by_role("button", name="Opening...")).to_be_visible()
    page.get_by_role("button", name="Choose a source segment").click()
    expect(page.get_by_role("button", name="Stop choosing")).to_be_visible()
    for route in held:
        route.continue_()
    page.unroute("http://127.0.0.1:57070/**")
    page.wait_for_selector(".pdf-page[data-painted='true']", timeout=15000)
    expect(page.locator(".pdf-box.pickable[data-segment='a1.p1.l7.c3']")).to_be_visible()
    mints = [url for status, url in screen.responses if url.endswith("/link")]
    assert len(held) == 1 and len(mints) == 1, (held, mints)
    screen.clean()


def test_an_unresolved_reference_is_labeled_and_never_highlighted(screen, desk, app_settings):
    case = desk.upload_case()
    corrupt_segment(app_settings, case["case_id"], "a1.p1.l1.c1", "Whitlock and Marsh")   # parse drifted
    page = screen.page
    goto_case(screen, case["case_id"])
    page.get_by_role("button", name="Buyer: show source").click()
    page.wait_for_selector(".pdf-page[data-painted='true']", timeout=15000)
    source = page.locator(".source-pane")
    expect(source.get_by_text("Not source-confirmed: QUOTE_NOT_IN_SEGMENT")).to_be_visible()
    expect(source.get_by_text("Source-confirmed", exact=True)).to_have_count(0)
    expect(page.locator(".pdf-box.evidence")).to_have_count(0)
    expect(page.locator(".draft-pane .badge.block", has_text="Not source-confirmed")).to_have_count(1)
    # A resolved field next to it still highlights.
    page.get_by_role("button", name="PO number: show source").click()
    expect(page.locator(".pdf-box.evidence[data-segment='ev-a1.p1.l2.c1']")).to_be_visible()
    screen.clean()


def test_bytes_that_do_not_match_the_original_are_not_displayed(screen, desk):
    case = desk.upload_case()
    page = screen.page
    impostor = make_pdf("WM-PO-IMPOSTOR")

    def swap(route):
        route.fulfill(status=200, body=impostor, headers={
            "Content-Type": "application/pdf", "Access-Control-Allow-Origin": route.request.headers.get("origin", "*")})

    page.route("http://127.0.0.1:57070/**", swap)
    goto_case(screen, case["case_id"])
    page.get_by_role("button", name="PO number: show source").click()
    expect(page.get_by_text("The downloaded bytes do not match this original. Not shown.")).to_be_visible()
    expect(page.locator(".pdf-page")).to_have_count(0)
    screen.clean()
