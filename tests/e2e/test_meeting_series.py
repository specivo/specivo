"""E2E: the meeting series pages.

Create a weekly series through the form, with a standing topic picked by the
issue autocomplete; the series page names the rule and lists the next
meetings in the admin's zone (UTC: 06:00 in Bangkok on Monday is 23:00 on
Sunday); Prepare opens the meeting of the first occurrence, and doing it
again opens the same one; an issue attached to that meeting and an action
item recorded for it, both through the API, are on the agenda of the
following occurrence; cancelling an occurrence marks it and takes Prepare away.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.meeting_series_page import SeriesForm, SeriesList, SeriesPage

pytestmark = [pytest.mark.e2e]


def next_monday() -> date:
    today = datetime.now(ZoneInfo("Asia/Bangkok")).date()
    return today + timedelta(days=7 + (7 - today.weekday()) % 7)


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "MSR")["key"]


def test_weekly_series_prepare_agenda_and_cancel(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    topic = create_issue(api_client, project, "Quarterly budget")
    follow_up = create_issue(api_client, project, "Send the supplier contract")

    listing = SeriesList(admin_page)
    listing.open(project)
    expect(admin_page.get_by_test_id("series-empty")).to_be_visible()
    listing.new.click()

    form = SeriesForm(admin_page)
    form.wait_ready()
    first = next_monday()
    form.name.fill("Weekly planning")
    form.date.fill(first.isoformat())
    form.start.fill("06:00")
    form.duration.fill("30")
    form.timezone.fill("Asia/Bangkok")
    form.freq.select_option("weekly")
    form.weekday("MO").click()
    expect(form.weekday("MO")).to_have_attribute("aria-pressed", "true")
    form.add_topic(topic["key"])
    form.save.click()

    series = SeriesPage(admin_page)
    expect(series.header).to_contain_text("Weekly planning")
    expect(series.rule).to_contain_text("Every week on Monday at 06:00 (Asia/Bangkok)")
    # The admin reads UTC: the first meeting is on the Sunday before, at 23:00, with 06:00 Bangkok beside it.
    sunday = (first - timedelta(days=1)).strftime("%a, %b %-d, %Y")
    expect(series.occurrence(0)).to_contain_text(sunday)
    expect(series.occurrence(0).get_by_test_id("occurrence-when")).to_contain_text("23:00")
    expect(series.occurrence(0).get_by_test_id("meeting-planned")).to_contain_text("06:00")
    expect(series.agenda).to_contain_text("Quarterly budget")

    # Prepare opens the meeting; doing it again opens the same one.
    series.prepare(0)
    expect(admin_page).to_have_url(re.compile(rf"/projects/{project}/meetings/\d+/$"))
    meeting_url = admin_page.url
    number = int(meeting_url.rstrip("/").split("/")[-1])
    expect(admin_page.get_by_test_id("meeting-series-place")).to_contain_text("Part of Weekly planning")
    expect(admin_page.get_by_test_id("meeting-series-agenda")).to_contain_text("Quarterly budget")
    admin_page.get_by_test_id("meeting-series-link").click()
    expect(series.occurrence(0).get_by_test_id("occurrence-prepare")).to_have_text(re.compile("Open"))
    series.prepare(0)
    expect(admin_page).to_have_url(meeting_url)

    # An open issue of that meeting is on the agenda of the following occurrence.
    resp = api_client.post(f"/api/v1/projects/{project}/meetings/{number}/links/", json={"target": follow_up["key"]})
    assert resp.status_code == 201, resp.text
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/{number}/action-items/", json={"text": "Book the venue for March"}
    )
    assert resp.status_code == 201, resp.text
    admin_page.get_by_test_id("meeting-series-link").click()
    series.show_agenda(1)
    expect(series.agenda.get_by_test_id("agenda-previous")).to_contain_text("Send the supplier contract")
    expect(series.agenda.get_by_test_id("agenda-action")).to_contain_text("Book the venue for March")
    expect(series.agenda.get_by_test_id("agenda-for")).to_contain_text((first + timedelta(days=6)).strftime("%b %-d"))

    # Cancelling the third occurrence marks it and takes Prepare away.
    series.cancel(2)
    expect(admin_page.get_by_test_id("series-notice-cancelled")).to_be_visible()
    expect(series.occurrence(2).get_by_test_id("meeting-status")).to_have_attribute("data-status", "cancelled")
    expect(series.occurrence(2).get_by_test_id("occurrence-prepare")).to_have_count(0)
    expect(series.occurrence(3).get_by_test_id("occurrence-prepare")).to_be_visible()

    listing.open(project)
    expect(listing.row("Weekly planning")).to_contain_text("Every week on Monday")
    tracker.assert_no_errors()
