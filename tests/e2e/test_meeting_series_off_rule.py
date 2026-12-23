"""E2E: prepared meetings that fall off a changed series rule.

A weekly Monday series with two prepared meetings is moved to Tuesday through
the form: the save's flash says two meetings no longer match and links to the
notice, which lists them with Edit and Delete; deleting one (after the
confirmation) leaves the other. At phone width the notice fits the screen.

With ``SPECIVO_SHOTS_DIR`` set, ``test_screenshots`` also saves the series page
before and after the change, desktop and phone, for the owner's review; it is
skipped otherwise.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.meeting_series_page import SeriesForm, SeriesPage

pytestmark = [pytest.mark.e2e]

BANGKOK = ZoneInfo("Asia/Bangkok")
PHONE = {"width": 375, "height": 812}
DESKTOP = {"width": 1280, "height": 900}


def next_monday() -> date:
    today = datetime.now(BANGKOK).date()
    return today + timedelta(days=7 + (7 - today.weekday()) % 7)


def _occurrence(n: int) -> str:
    local = datetime.combine(next_monday() + timedelta(weeks=n), time(6, 0), BANGKOK)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _series_with_meetings(api: httpx.Client, key: str, name: str) -> int:
    """A Monday 06:00 Bangkok series with its first two occurrences prepared; its id."""
    resp = api.post(
        f"/api/v1/projects/{key}/meeting-series/",
        json={
            "name": name,
            "dtstart": f"{next_monday().isoformat()}T06:00:00",
            "timezone": "Asia/Bangkok",
            "duration_minutes": 45,
            "recurrence": {"freq": "weekly", "byday": ["MO"]},
        },
    )
    assert resp.status_code == 201, resp.text
    series_id = int(resp.json()["id"])
    for n in (0, 1):
        made = api.post(
            f"/api/v1/projects/{key}/meeting-series/{series_id}/occurrences/", json={"occurrence_at": _occurrence(n)}
        )
        assert made.status_code == 201, made.text
    return series_id


def _move_to_tuesday(page: Page) -> None:
    page.get_by_test_id("series-edit").click()
    form = SeriesForm(page)
    form.wait_ready()
    form.weekday("MO").click()
    form.weekday("TU").click()
    expect(form.weekday("TU")).to_have_attribute("aria-pressed", "true")
    expect(form.weekday("MO")).to_have_attribute("aria-pressed", "false")
    form.save.click()


def _fits_the_width(page: Page) -> None:
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, f"page overflows by {overflow}px"
    width = page.viewport_size["width"] if page.viewport_size else PHONE["width"]
    for button in page.get_by_test_id("series-off-rule").locator(".sp-btn").all():
        box = button.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width


def test_rule_change_flags_prepared_meetings_and_one_is_deleted(admin_page: Page, api_client: httpx.Client) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = create_project(api_client, "MSF")["key"]
    series_id = _series_with_meetings(api_client, key, "Weekly planning")

    series = SeriesPage(admin_page)
    series.open(key, series_id)
    expect(admin_page.get_by_test_id("series-off-rule")).to_have_count(0)

    _move_to_tuesday(admin_page)
    flash = admin_page.get_by_test_id("series-notice-off-rule")
    expect(flash).to_contain_text("2 prepared meetings no longer match the series' schedule.")
    notice = admin_page.get_by_test_id("series-off-rule")
    expect(notice).to_contain_text("2 prepared meetings are off the schedule")
    rows = notice.get_by_test_id("off-rule-meeting")
    expect(rows).to_have_count(2)
    expect(rows.first.get_by_test_id("off-rule-edit")).to_be_visible()
    flash.get_by_role("link", name="Review them").click()
    expect(admin_page).to_have_url(f"{admin_page.url.split('#')[0]}#sp-series-off-rule")

    # The new schedule's Tuesday meetings show beside the kept Monday ones.
    expect(series.occurrence(0).get_by_test_id("occurrence-meeting")).to_be_visible()

    admin_page.once("dialog", lambda dialog: dialog.accept())
    rows.first.get_by_test_id("off-rule-delete").click()
    expect(admin_page.get_by_test_id("series-notice-deleted")).to_be_visible()
    expect(admin_page.get_by_test_id("off-rule-meeting")).to_have_count(1)
    expect(admin_page.get_by_test_id("series-off-rule")).to_contain_text("1 prepared meeting is off the schedule")

    admin_page.set_viewport_size(PHONE)
    admin_page.reload()
    expect(admin_page.get_by_test_id("series-off-rule")).to_be_visible()
    _fits_the_width(admin_page)
    tracker.assert_no_errors()


@pytest.mark.skipif(not os.environ.get("SPECIVO_SHOTS_DIR"), reason="screenshots only on request")
def test_screenshots(admin_page: Page, api_client: httpx.Client) -> None:
    shots = Path(os.environ["SPECIVO_SHOTS_DIR"])
    shots.mkdir(parents=True, exist_ok=True)
    resp = api_client.post("/api/v1/projects/", json={"name": "ACME Corp", "identifier": "acme", "key": "ACME"})
    assert resp.status_code in (201, 409, 422), resp.text
    series_id = _series_with_meetings(api_client, "ACME", "Weekly planning")

    series = SeriesPage(admin_page)
    for label, size in (("desktop", DESKTOP), ("phone", PHONE)):
        admin_page.set_viewport_size(size)
        series.open("ACME", series_id)
        admin_page.screenshot(path=str(shots / f"before-{label}.png"), full_page=True)

    admin_page.set_viewport_size(DESKTOP)
    series.open("ACME", series_id)
    _move_to_tuesday(admin_page)
    expect(admin_page.get_by_test_id("series-notice-off-rule")).to_be_visible()
    admin_page.screenshot(path=str(shots / "after-desktop.png"), full_page=True)
    admin_page.set_viewport_size(PHONE)
    admin_page.reload()
    expect(admin_page.get_by_test_id("series-off-rule")).to_be_visible()
    _fits_the_width(admin_page)
    admin_page.screenshot(path=str(shots / "after-phone.png"), full_page=True)
