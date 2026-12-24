"""E2E: the reschedule preview dialog on the issue page, the edit form and the issue list.

A three-issue chain (A precedes B precedes C, C with slack) is built over the
API for each test with explicit December 2026 dates. Every result is read
back from each issue's own page or the API, never from the dialog's own
words: both dates of each successor, the history entry, the conflict notice.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.conftest import VIEWPORTS
from tests.e2e.pages.calendar_page import join_as_developer
from tests.e2e.pages.reschedule_preview import ReschedulePreview
from tests.e2e.test_calendar_consistency import _context, _make_user

pytestmark = [pytest.mark.e2e]


@dataclass
class Chain:
    project: str
    a: str  # Dec 1-5
    b: str  # Dec 6-10, follows A
    c: str  # Dec 20-22, follows B with slack


def _precedes(api: httpx.Client, pred: str, succ: str) -> None:
    resp = api.post(f"/api/v1/issues/{pred}/relations/", json={"issue_to_key": succ, "relation_type": "precedes"})
    assert resp.status_code == 201, resp.text


def _dates(api: httpx.Client, key: str) -> tuple[str | None, str | None]:
    data = api.get(f"/api/v1/issues/{key}/").json()
    return data["start_date"], data["due_date"]


@pytest.fixture
def chain(api_client: httpx.Client) -> Chain:
    project = create_project(api_client, prefix="RSP")["key"]
    a = create_issue(api_client, project, "Lay the foundation", start_date="2026-12-01", due_date="2026-12-05")["key"]
    b = create_issue(api_client, project, "Raise the walls", start_date="2026-12-06", due_date="2026-12-10")["key"]
    c = create_issue(api_client, project, "Paint the facade", start_date="2026-12-20", due_date="2026-12-22")["key"]
    _precedes(api_client, a, b)
    _precedes(api_client, b, c)
    return Chain(project, a, b, c)


@pytest.fixture
def dialog(admin_page: Page) -> ReschedulePreview:
    return ReschedulePreview(admin_page)


# ---------------------------------------------------------------------------
# Criteria 1-4 on the issue page
# ---------------------------------------------------------------------------


def test_due_change_lists_the_successor_and_apply_moves_both(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.a)
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    expect(dialog.title).to_have_text("Check the new dates")
    # The successor's old and new start and due dates (Dec 6-10 -> Dec 9-13).
    expect(dialog.start_cell(chain.b)).to_contain_text("Dec 6, 2026")
    expect(dialog.start_cell(chain.b)).to_contain_text("Dec 9, 2026")
    expect(dialog.due_cell(chain.b)).to_contain_text("Dec 10, 2026")
    expect(dialog.due_cell(chain.b)).to_contain_text("Dec 13, 2026")
    expect(dialog.row(chain.b)).to_contain_text(f"Follows {chain.a}")
    expect(dialog.row(chain.c)).to_have_count(0)  # C has slack
    expect(dialog.apply).to_have_text("Apply to 2 issues")
    expect(dialog.apply).to_be_enabled()

    dialog.apply_and_reload()

    dialog.expect_notice("Dates saved: 2 issues moved.")
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-08")
    assert _dates(api_client, chain.c) == ("2026-12-20", "2026-12-22")
    # The successor's own page: both dates and a history entry, and no confirmation (it was shown once).
    dialog.open_issue(chain.b)
    dialog.expect_no_notice()
    expect(dialog.start_input).to_have_value("2026-12-09")
    expect(dialog.due_input).to_have_value("2026-12-13")
    expect(dialog.page.locator("body")).to_contain_text(f"Rescheduled: follows {chain.a}")
    expect(dialog.conflict).to_have_count(0)


def test_change_only_this_issue_leaves_the_successor_in_conflict(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.a)
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    expect(dialog.only).to_have_text("Change only this issue")
    with dialog.page.expect_navigation():
        dialog.only.click()

    dialog.expect_notice("Dates saved: 1 issue moved.")
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-08")
    assert _dates(api_client, chain.b) == ("2026-12-06", "2026-12-10")
    dialog.open_issue(chain.b)
    expect(dialog.conflict).to_contain_text(f"Starts before {chain.a} ends, 3 days short")


def test_an_issue_without_successors_saves_without_the_dialog(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.c)
    with dialog.page.expect_navigation():
        dialog.change_due("2026-12-23")
    dialog.expect_closed()
    dialog.expect_notice("Dates saved: 1 issue moved.")
    assert _dates(api_client, chain.c) == ("2026-12-20", "2026-12-23")


def test_cancel_changes_nothing_and_restores_the_field(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.a)
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    dialog.cancel.click()
    dialog.expect_closed()
    expect(dialog.due_input).to_have_value("2026-12-05")
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-05")
    # Nothing was saved, so nothing is kept to confirm.
    dialog.page.reload()
    dialog.page.wait_for_function("() => window.Alpine !== undefined")
    dialog.expect_no_notice()
    assert _dates(api_client, chain.b) == ("2026-12-06", "2026-12-10")


def test_both_sidebar_dates_go_in_one_preview(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.a)
    # Moving from one date to the other asks nothing yet; leaving the second asks about both.
    dialog.start_input.fill("2026-12-02")
    # (Tab first walks the date's own day, month and year parts, so move focus directly.)
    dialog.due_input.focus()
    expect(dialog.due_input).to_be_focused()
    dialog.expect_closed()
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    expect(dialog.start_cell(chain.a)).to_contain_text("Dec 2, 2026")
    expect(dialog.due_cell(chain.a)).to_contain_text("Dec 8, 2026")
    expect(dialog.due_cell(chain.b)).to_contain_text("Dec 13, 2026")
    dialog.cancel.click()
    dialog.expect_closed()
    # Cancel puts both fields back and says so.
    expect(dialog.start_input).to_have_value("2026-12-01")
    expect(dialog.due_input).to_have_value("2026-12-05")
    expect(dialog.page.get_by_test_id("issue-date-live")).to_have_text("The dates were not changed.")
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-05")


def test_a_stale_plan_says_dates_changed_and_shows_a_fresh_table(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.a)
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    expect(dialog.start_cell(chain.b)).to_contain_text("Dec 6, 2026")
    # Someone moves the successor between the preview and the confirmation.
    lock = api_client.get(f"/api/v1/issues/{chain.b}/").json()["lock_version"]
    moved = api_client.patch(
        f"/api/v1/issues/{chain.b}/",
        json={"start_date": "2026-12-07", "due_date": "2026-12-11", "lock_version": lock},
    )
    assert moved.status_code == 200, moved.text

    dialog.apply.click()
    expect(dialog.status).to_have_text("Dates changed meanwhile. Check the new preview.")
    # The fresh table starts from the successor's new dates (Dec 7-11 -> Dec 9-13).
    expect(dialog.start_cell(chain.b)).to_contain_text("Dec 7, 2026")
    expect(dialog.due_cell(chain.b)).to_contain_text("Dec 11, 2026")
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-05")

    dialog.apply_and_reload()
    assert _dates(api_client, chain.b) == ("2026-12-09", "2026-12-13")


def test_keyboard_only_path(dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client) -> None:
    page = dialog.page
    dialog.open_issue(chain.a)
    dialog.due_input.focus()
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    # The title takes focus, so the dialog is announced by its name.
    expect(dialog.title).to_be_focused()
    # Tab never leaves the dialog, forwards or backwards.
    for _ in range(8):
        page.keyboard.press("Tab")
        assert page.evaluate("() => document.querySelector('[data-sp-rsp-dialog]').contains(document.activeElement)")
    for _ in range(8):
        page.keyboard.press("Shift+Tab")
        assert page.evaluate("() => document.querySelector('[data-sp-rsp-dialog]').contains(document.activeElement)")
    # Escape cancels and focus returns to the date field.
    page.keyboard.press("Escape")
    dialog.expect_closed()
    expect(dialog.due_input).to_be_focused()
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-05")

    # Again, and this time apply with Enter.
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    expect(dialog.apply).to_be_enabled()
    for _ in range(6):
        if page.evaluate("() => document.activeElement && document.activeElement.dataset.testid") == "reschedule-apply":
            break
        page.keyboard.press("Tab")
    expect(dialog.apply).to_be_focused()
    with page.expect_navigation():
        page.keyboard.press("Enter")
    assert _dates(api_client, chain.b) == ("2026-12-09", "2026-12-13")


def test_fix_dates_from_the_conflict_notice(dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client) -> None:
    lock = api_client.get(f"/api/v1/issues/{chain.a}/").json()["lock_version"]
    api_client.patch(f"/api/v1/issues/{chain.a}/", json={"due_date": "2026-12-08", "lock_version": lock})
    dialog.open_issue(chain.b)
    expect(dialog.conflict).to_contain_text(f"Starts before {chain.a} ends, 3 days short")
    dialog.fix.click()
    dialog.expect_open()
    expect(dialog.start_cell(chain.b)).to_contain_text("Dec 9, 2026")
    expect(dialog.due_cell(chain.b)).to_contain_text("Dec 13, 2026")
    dialog.apply_and_reload()
    dialog.expect_notice("Dates saved: 1 issue moved.")
    assert _dates(api_client, chain.b) == ("2026-12-09", "2026-12-13")
    dialog.open_issue(chain.b)
    expect(dialog.conflict).to_have_count(0)


# ---------------------------------------------------------------------------
# The edit form and the bulk date form
# ---------------------------------------------------------------------------


def test_the_edit_form_applies_the_cascade_and_saves_the_other_fields(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    page = dialog.page
    page.goto(f"/issue/{chain.a}/edit/")
    page.wait_for_function("() => window.Alpine !== undefined")
    page.locator("#due_date").fill("2026-12-08")
    page.locator("#subject").fill("Lay the deep foundation")
    page.locator(".form-actions .sp-btn-primary").click()
    dialog.expect_open()
    expect(dialog.due_cell(chain.b)).to_contain_text("Dec 13, 2026")
    dialog.apply.click()
    page.wait_for_url(f"**/issue/{chain.a}/")
    # The issue page the form goes to confirms the cascade.
    dialog.expect_notice("Dates saved: 2 issues moved.")
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-08")
    assert _dates(api_client, chain.b) == ("2026-12-09", "2026-12-13")
    assert api_client.get(f"/api/v1/issues/{chain.a}/").json()["subject"] == "Lay the deep foundation"


def test_the_edit_form_stops_when_someone_else_saved_meanwhile(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_edit(chain.a)
    # Someone else edits the issue after the form was loaded.
    lock = api_client.get(f"/api/v1/issues/{chain.a}/").json()["lock_version"]
    other = api_client.patch(f"/api/v1/issues/{chain.a}/", json={"subject": "Pour the slab", "lock_version": lock})
    assert other.status_code == 200, other.text

    dialog.page.locator("#due_date").fill("2026-12-08")
    dialog.page.locator("#subject").fill("Lay the deep foundation")
    dialog.save_edit()
    expect(dialog.stale).to_contain_text("Someone else changed this issue meanwhile.")
    dialog.expect_closed()
    # Their edit stays, and no date moved.
    assert api_client.get(f"/api/v1/issues/{chain.a}/").json()["subject"] == "Pour the slab"
    assert _dates(api_client, chain.a) == ("2026-12-01", "2026-12-05")
    assert _dates(api_client, chain.b) == ("2026-12-06", "2026-12-10")


def test_the_edit_form_saves_a_cleared_date_without_the_dialog(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    page = dialog.page
    dialog.open_edit(chain.a)
    page.locator("#start_date").fill("2026-12-07")
    page.locator("#due_date").fill("")
    dialog.save_edit()
    page.wait_for_url(f"**/issue/{chain.a}/")
    assert _dates(api_client, chain.a) == ("2026-12-07", None)
    assert _dates(api_client, chain.b) == ("2026-12-06", "2026-12-10")


def test_bulk_change_only_the_selected_issues_leaves_the_successor(
    dialog: ReschedulePreview, api_client: httpx.Client
) -> None:
    project = create_project(api_client, prefix="RSO")["key"]
    left = create_issue(api_client, project, "Left wing", start_date="2026-12-01", due_date="2026-12-04")["key"]
    right = create_issue(api_client, project, "Right wing", start_date="2026-12-01", due_date="2026-12-05")["key"]
    roof = create_issue(api_client, project, "Roof", start_date="2026-12-06", due_date="2026-12-08")["key"]
    _precedes(api_client, left, roof)
    _precedes(api_client, right, roof)

    dialog.open_list(project)
    dialog.select(left)
    dialog.select(right)
    dialog.bulk_dates(due="2026-12-09")
    dialog.expect_open()
    with dialog.page.expect_navigation():
        dialog.only.click()

    dialog.expect_notice("Dates saved: 2 issues moved.")
    assert _dates(api_client, left) == ("2026-12-01", "2026-12-09")
    assert _dates(api_client, right) == ("2026-12-01", "2026-12-09")
    assert _dates(api_client, roof) == ("2026-12-06", "2026-12-08")


def test_bulk_two_issues_with_a_shared_successor_move_it_once(
    dialog: ReschedulePreview, api_client: httpx.Client
) -> None:
    project = create_project(api_client, prefix="RSB")["key"]
    left = create_issue(api_client, project, "Left wing", start_date="2026-12-01", due_date="2026-12-04")["key"]
    right = create_issue(api_client, project, "Right wing", start_date="2026-12-01", due_date="2026-12-05")["key"]
    roof = create_issue(api_client, project, "Roof", start_date="2026-12-06", due_date="2026-12-08")["key"]
    _precedes(api_client, left, roof)
    _precedes(api_client, right, roof)

    dialog.open_list(project)
    dialog.select(left)
    dialog.select(right)
    expect(dialog.page.get_by_test_id("bulk-dates-count")).to_have_text("2 issues selected")
    dialog.bulk_dates(due="2026-12-09")
    dialog.expect_open()
    expect(dialog.row(roof)).to_have_count(1)
    expect(dialog.start_cell(roof)).to_contain_text("Dec 10, 2026")
    expect(dialog.only).to_have_text("Change only the selected issues")
    dialog.apply_and_reload()

    dialog.expect_notice("Dates saved: 3 issues moved.")
    assert _dates(api_client, left) == ("2026-12-01", "2026-12-09")
    assert _dates(api_client, right) == ("2026-12-01", "2026-12-09")
    dialog.open_issue(roof)
    expect(dialog.start_input).to_have_value("2026-12-10")
    expect(dialog.due_input).to_have_value("2026-12-12")


# ---------------------------------------------------------------------------
# The confirmation after the reload (page notice)
# ---------------------------------------------------------------------------


def test_the_confirmation_is_read_out_once_and_dismiss_keeps_the_focus_on_the_page(
    dialog: ReschedulePreview, chain: Chain
) -> None:
    page = dialog.page
    dialog.open_issue(chain.a)
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    dialog.apply_and_reload()

    dialog.expect_notice("Dates saved: 2 issues moved.")
    # A polite live region that was in the page before its text; the visible copy is not read twice.
    expect(dialog.notice_live).to_have_attribute("aria-live", "polite")
    expect(dialog.notice_text).to_have_attribute("aria-hidden", "true")
    expect(dialog.notice_close).to_have_accessible_name("Dismiss")
    expect(page.get_by_role("group", name="Dates saved: 2 issues moved.")).to_be_visible()

    dialog.notice_close.focus()
    page.keyboard.press("Enter")
    dialog.expect_no_notice()
    # The focus lands on the page heading, for that once (no tabindex left behind).
    heading = page.locator("main h1").first
    expect(heading).to_be_focused()
    page.keyboard.press("Tab")
    expect(heading).not_to_have_attribute("tabindex", "-1")

    # Shown once: a second reload has nothing to confirm.
    page.reload()
    page.wait_for_function("() => window.Alpine !== undefined")
    dialog.expect_no_notice()


def test_clearing_a_sidebar_date_confirms_the_save(
    dialog: ReschedulePreview, chain: Chain, api_client: httpx.Client
) -> None:
    dialog.open_issue(chain.c)
    with dialog.page.expect_navigation():
        dialog.change_due("")
    dialog.expect_notice("Dates saved.")
    assert _dates(api_client, chain.c) == ("2026-12-20", None)


def test_a_note_kept_for_another_page_or_too_long_ago_is_dropped(dialog: ReschedulePreview, chain: Chain) -> None:
    page = dialog.page
    dialog.open_issue(chain.a)
    page.evaluate(
        """() => sessionStorage.setItem('sp-page-notice',
             JSON.stringify({path: '/projects/', text: 'Elsewhere', at: Date.now()}))"""
    )
    page.reload()
    page.wait_for_function("() => window.Alpine !== undefined")
    dialog.expect_no_notice()
    assert page.evaluate("() => sessionStorage.getItem('sp-page-notice')") is None

    page.evaluate(
        """() => sessionStorage.setItem('sp-page-notice',
             JSON.stringify({path: location.pathname, text: 'Stale', at: Date.now() - 120000}))"""
    )
    page.reload()
    page.wait_for_function("() => window.Alpine !== undefined")
    dialog.expect_no_notice()
    assert page.evaluate("() => sessionStorage.getItem('sp-page-notice')") is None


def test_a_failed_bulk_save_keeps_no_confirmation(dialog: ReschedulePreview, api_client: httpx.Client) -> None:
    project = create_project(api_client, prefix="RSF")["key"]
    first = create_issue(api_client, project, "Left wing", start_date="2026-12-01", due_date="2026-12-04")["key"]
    roof = create_issue(api_client, project, "Roof", start_date="2026-12-05", due_date="2026-12-08")["key"]
    _precedes(api_client, first, roof)
    page = dialog.page
    page.route("**/api/v1/issues/bulk-update/", lambda route: route.fulfill(status=500, body="{}"))
    dialog.open_list(project)
    dialog.select(first)
    dialog.bulk_dates(due="2026-12-09")
    dialog.expect_open()
    dialog.only.click()
    expect(page.get_by_test_id("bulk-dates-error")).to_contain_text("Some dates could not be saved.")
    assert page.evaluate("() => sessionStorage.getItem('sp-page-notice')") is None


# ---------------------------------------------------------------------------
# Responsive: the dialog at the mobile and tablet viewports
# ---------------------------------------------------------------------------


@pytest.fixture(params=["mobile", "tablet"])
def small_page(request, browser: Browser, e2e_server: str, _admin_auth) -> Iterator[Page]:
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, viewport=VIEWPORTS[request.param])
    context.add_cookies(cookies)
    page = context.new_page()
    yield page
    page.close()
    context.close()


def test_the_dialog_fits_small_viewports(small_page: Page, chain: Chain) -> None:
    dialog = ReschedulePreview(small_page)
    dialog.open_issue(chain.a)
    dialog.change_due("2026-12-08")
    dialog.expect_open()
    width = small_page.viewport_size["width"]
    height = small_page.viewport_size["height"]
    box = dialog.dialog.bounding_box()
    assert box is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    assert box["y"] >= 0 and box["y"] + box["height"] <= height
    overflow = small_page.evaluate(
        """() => {
            const d = document.querySelector('[data-sp-rsp-dialog]');
            const body = d.querySelector('.sp-rsp-body');
            return {
                page: document.documentElement.scrollWidth > window.innerWidth,
                body: body.scrollWidth > body.clientWidth,
            };
        }"""
    )
    assert overflow == {"page": False, "body": False}
    for button in (dialog.apply, dialog.only, dialog.cancel):
        b = button.bounding_box()
        assert b is not None and b["x"] >= 0 and b["x"] + b["width"] <= width
        assert b["height"] >= 36


# ---------------------------------------------------------------------------
# A follower the reader cannot see
# ---------------------------------------------------------------------------


def test_a_hidden_follower_that_must_move_refuses_the_apply_and_apply_stays_off(
    browser: Browser, api_client: httpx.Client, e2e_server: str
) -> None:
    """The preview only says hidden issues follow; the refused apply leaves Apply off for that plan."""
    reader = _make_user(api_client, e2e_server, "rspreader")
    project = create_project(api_client, prefix="RSH")["key"]
    join_as_developer(api_client, project, reader.user_id)
    lead = create_issue(
        api_client,
        project,
        "Lay the foundation",
        start_date="2026-12-01",
        due_date="2026-12-05",
        assigned_to_id=reader.user_id,
    )["key"]
    secret = create_issue(
        api_client, project, "Quiet harbour plan", start_date="2026-12-06", due_date="2026-12-09", is_private=True
    )["key"]
    _precedes(api_client, lead, secret)
    context = _context(browser, reader, e2e_server, "Asia/Bangkok")
    page = context.new_page()
    try:
        dialog = ReschedulePreview(page)
        dialog.open_issue(lead)
        dialog.change_due("2026-12-08")
        dialog.expect_open()
        expect(page.get_by_test_id("reschedule-hidden")).to_contain_text("Issues you cannot see follow this change.")
        expect(dialog.apply).to_have_attribute("aria-disabled", "false")
        with page.expect_response(lambda r: "/api/v1/scheduling/apply/" in r.url) as resp:
            dialog.apply.click()
        assert resp.value.status == 403
        expect(dialog.status).to_contain_text("Some of these issues cannot be moved")
        expect(dialog.apply).to_have_attribute("aria-disabled", "true")
        expect(dialog.only).to_have_attribute("aria-disabled", "false")
        assert secret not in page.content() and "Quiet harbour" not in page.content()
        assert _dates(api_client, lead) == ("2026-12-01", "2026-12-05")
        assert _dates(api_client, secret) == ("2026-12-06", "2026-12-09")
    finally:
        page.close()
        context.close()
        reader.api.close()
