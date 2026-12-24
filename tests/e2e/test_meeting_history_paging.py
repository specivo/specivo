"""E2E: paging through a meeting's History tab, and acting on a redaction found on page 2.

The meeting's passage 2 was redacted, then passage 1 edited 50 times, so the
redaction is on the second page. An administrator opens the History tab,
follows the pager to page 2: only the panel is swapped (htmx), the address
bar names page 2 and the focus is on the tab's heading. The redaction's purge
button on that page opens its confirm dialog, wired after the swap; Escape
closes it. Confirming the purge opens page 2 again, on the redaction's row.
An error answer to a pager link (a rate limit) loads the page instead of emptying the tab.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.test_redaction_purge import SECRET, VTT, _browser_headers

pytestmark = [pytest.mark.e2e]

EDITS = 50


@pytest.fixture
def paged(api_client: httpx.Client, admin_page: Page) -> tuple[str, int, str]:
    project = create_project(api_client, "MHE")["key"]
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={"title": "Vault sync", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok", "status": "held"},
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    assert api_client.post(base + "transcript/", json={"content": VTT, "filename": "v.vtt"}).status_code == 201
    two = next(p for p in api_client.get(base + "passages/").json()["items"] if p["number"] == 2)
    start = len("The vault code is ")
    body = {"start": start, "end": start + len(SECRET), "lock_version": two["lock_version"]}
    resp = admin_page.request.post(base + "passages/2/redact/", data=body, headers=_browser_headers(admin_page))
    assert resp.status == 200, resp.text()
    redaction_id = admin_page.request.get(base + "redactions/").json()["items"][0]["id"]
    for i in range(1, EDITS + 1):
        one = next(p for p in api_client.get(base + "passages/").json()["items"] if p["number"] == 1)
        text = {"text": f"Good morning {i}.", "lock_version": one["lock_version"]}
        edit = api_client.patch(base + "passages/1/", json=text)
        assert edit.status_code == 200, edit.text
    return project, number, redaction_id


def test_the_pager_swaps_the_history_and_page_two_acts_on_its_redaction(
    admin_page: Page, paged: tuple[str, int, str]
) -> None:
    project, number, redaction_id = paged
    errors = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{project}/meetings/{number}/?tab=history")
    expect(admin_page.get_by_test_id("history-row")).to_have_count(EDITS)
    expect(admin_page.get_by_test_id("history-purge")).to_have_count(0)
    admin_page.evaluate("window.spNotReloaded = true")

    pager = admin_page.get_by_test_id("history-pager")
    pager.get_by_role("link", name="Next page").click()
    expect(admin_page).to_have_url(re.compile(r"\?tab=history&page=2$"))
    expect(admin_page.get_by_test_id("history-row")).to_have_count(2)
    # The hidden ", page 2 of 2" is read with the heading (Chromium joins the parts with a space).
    expect(admin_page.get_by_role("heading", name=re.compile(r"^Transcript history ?, page 2 of 2$"))).to_be_focused()
    assert admin_page.evaluate("window.spNotReloaded") is True, "the pager loaded the whole page"

    button = admin_page.get_by_test_id("history-purge")
    expect(button).to_have_attribute("data-sp-redaction", redaction_id)
    dialog = admin_page.get_by_role("alertdialog", name="Purge the hidden text permanently?")
    button.click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_test_id("purge-target")).to_contain_text("Passage 2")
    admin_page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()

    button.click()
    with admin_page.expect_navigation():
        dialog.get_by_test_id("purge-confirm").click()
    expect(admin_page).to_have_url(re.compile(rf"page=2.*#history-redaction-{redaction_id}$"))
    expect(admin_page.get_by_test_id("meeting-purged")).to_be_visible()
    expect(admin_page.locator(f"#history-redaction-{redaction_id}")).to_be_focused()
    expect(admin_page.get_by_test_id("history-purged")).to_have_count(1)
    errors.assert_no_errors()


def test_an_error_answer_to_the_pager_loads_the_page_instead_of_emptying_the_tab(
    admin_page: Page, paged: tuple[str, int, str]
) -> None:
    project, number, _redaction_id = paged
    admin_page.goto(f"/projects/{project}/meetings/{number}/?tab=history")
    expect(admin_page.get_by_test_id("history-row")).to_have_count(EDITS)

    def rate_limited(route: Route) -> None:
        if route.request.headers.get("hx-request") == "true":
            route.fulfill(status=429, body="<p>Too many requests.</p>", content_type="text/html")
        else:
            route.continue_()

    admin_page.route(re.compile(r".*[?&]page=2$"), rate_limited)
    with admin_page.expect_navigation():
        admin_page.get_by_test_id("history-pager").get_by_role("link", name="Next page").click()
    expect(admin_page).to_have_url(re.compile(r"\?tab=history&page=2$"))
    expect(admin_page.get_by_test_id("history-panel")).to_be_visible()
    expect(admin_page.get_by_test_id("history-row")).to_have_count(2)
