"""E2E: a meeting that ends on a later day names the end's day on its page and in the list, on desktop and phone.

The meeting runs 30 hours, from 10:00 on Thursday 10 December to 16:00 on
Friday in Bangkok; the admin reads in UTC, so both lines (the reader's and
the planned zone's) carry the end's day. On a phone the line wraps without
making the page scroll sideways.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

PHONE = {"width": 390, "height": 844}


@pytest.fixture
def long_meeting(api_client: httpx.Client) -> tuple[str, dict]:
    project = create_project(api_client, "MED", name="ACME Platform")["key"]
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={
            "title": "Release weekend",
            "starts_at": "2026-12-10T10:00:00",
            "ends_at": "2026-12-11T16:00:00",
            "timezone": "Asia/Bangkok",
        },
    )
    assert resp.status_code == 201, resp.text
    return project, resp.json()


def _no_sideways_scroll(page: Page) -> None:
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 1, f"the page scrolls sideways by {overflow}px"


@pytest.mark.parametrize("viewport", [None, PHONE], ids=["desktop", "phone"])
def test_the_page_and_the_list_name_the_end_day(
    admin_page: Page, long_meeting: tuple[str, dict], viewport: dict | None
) -> None:
    project, made = long_meeting
    if viewport:
        admin_page.set_viewport_size(viewport)
    tracker = ConsoleErrorTracker().attach(admin_page)

    admin_page.goto(f"/projects/{project}/meetings/{made['number']}/")
    when = admin_page.get_by_test_id("meeting-when")
    expect(when.get_by_test_id("meeting-when-end-day")).to_have_text("Fri, Dec 11, 09:00")
    expect(when.get_by_test_id("meeting-planned")).to_contain_text("Thu, Dec 10, 2026, 10:00 – Fri, Dec 11, 16:00")
    _no_sideways_scroll(admin_page)

    admin_page.goto(f"/projects/{project}/meetings/")
    row = admin_page.get_by_test_id("meeting-row-when")
    expect(row.get_by_test_id("meeting-row-when-end-day")).to_have_text("Fri, Dec 11, 09:00")
    _no_sideways_scroll(admin_page)
    tracker.assert_no_errors()
