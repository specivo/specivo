"""E2E: the meeting pages.

Create a meeting through the form with a guest who has no account, open it
from the list; a seeded transcript and a short generated recording: clicking
a passage's time seeks the player to that time plus the media offset; a link
to a passage beyond the first page loads it and marks it; the Links tab
attaches an issue. The admin's zone is UTC.
"""

from __future__ import annotations

import io
import re
import wave

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.meeting_page import MeetingForm, MeetingList, MeetingPage

pytestmark = [pytest.mark.e2e]

SPEAKERS = ("Alex Kim", "Priya Nair", "Somchai Wong")


def silence_wav(seconds: int) -> bytes:
    """A mono 8 kHz, 8-bit WAV of *seconds* of silence: small, and every browser plays it."""
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(1)
        handle.setframerate(8000)
        handle.writeframes(b"\x80" * 8000 * seconds)
    return out.getvalue()


def transcript(count: int) -> str:
    """*count* passages, five seconds apart, three passages a turn."""
    lines = []
    for n in range(count):
        minutes, seconds = divmod(n * 5, 60)
        hours, minutes = divmod(minutes, 60)
        speaker = SPEAKERS[(n // 3) % 3]
        lines.append(f"[{hours:02d}:{minutes:02d}:{seconds:02d}] {speaker}: Point {n + 1} of the review.")
    return "\n".join(lines)


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "MTG")["key"]


@pytest.fixture
def seeded(api_client: httpx.Client, project: str) -> dict:
    """A held meeting with 700 passages, a 90-second recording and a media offset of 1.5 s."""
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={
            "title": "Release review",
            "starts_at": "2026-11-20T10:00:00",
            "timezone": "Asia/Bangkok",
            "status": "held",
            "media_offset_ms": 1500,
        },
    )
    assert resp.status_code == 201, resp.text
    meeting = resp.json()
    base = f"/api/v1/projects/{project}/meetings/{meeting['number']}/"
    imported = api_client.post(base + "transcript/", json={"content": transcript(700), "filename": "review.txt"})
    assert imported.status_code == 201, imported.text
    media = api_client.post(base + "media/", files={"file": ("review.wav", silence_wav(90), "audio/wav")})
    assert media.status_code == 201, media.text
    return meeting


def test_create_with_a_guest_and_open_it(admin_page: Page, project: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    listing = MeetingList(admin_page)
    listing.open(project)
    expect(admin_page.get_by_test_id("meetings-empty")).to_be_visible()
    listing.new.click()

    form = MeetingForm(admin_page)
    form.wait_ready()
    form.title.fill("Supplier kickoff")
    form.date.fill("2026-12-10")
    form.start.fill("10:00")
    form.end.fill("11:00")
    form.timezone.fill("Asia/Bangkok")
    form.location.fill("Room 4")
    form.add_guest("Napat Srisuk")
    form.save.click()

    page = MeetingPage(admin_page)
    expect(page.header).to_contain_text("Supplier kickoff")
    expect(admin_page.get_by_role("status").filter(has_text="Meeting created.")).to_be_visible()
    # 10:00 in Bangkok is 03:00 for the admin, who reads UTC; the planned time stays named.
    expect(page.header).to_contain_text("03:00")
    expect(admin_page.get_by_test_id("meeting-planned")).to_contain_text("10:00")
    expect(page.details).to_contain_text("Napat Srisuk")
    expect(admin_page.get_by_test_id("transcript-empty")).to_be_visible()

    listing.open(project)
    expect(listing.row("Supplier kickoff")).to_be_visible()
    listing.row("Supplier kickoff").get_by_role("link", name="Supplier kickoff").click()
    expect(page.header).to_contain_text("Supplier kickoff")
    expect(admin_page.get_by_test_id("sidebar-project-meetings")).to_have_attribute("aria-current", "page")
    tracker.assert_no_errors()


def test_clicking_a_time_seeks_the_recording(admin_page: Page, project: str, seeded: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    page = MeetingPage(admin_page)
    page.open(project, seeded["number"])
    expect(page.passages).to_have_count(200)
    expect(page.status).to_contain_text("700 passages")
    admin_page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').readyState >= 1")

    # Passage 14 starts at 1:05; the recording runs 1.5 s ahead of the transcript.
    page.time_of(14).click()
    admin_page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').currentTime >= 66.4")
    assert 66.4 <= page.current_time() < 69, page.current_time()
    expect(page.passage(14)).to_have_class(re.compile(r"\bsp-transcript-current\b"))
    expect(admin_page).to_have_url(re.compile(r"#p14$"))
    tracker.assert_no_errors()


def test_scrolling_loads_more_passages(admin_page: Page, project: str, seeded: dict) -> None:
    page = MeetingPage(admin_page)
    page.open(project, seeded["number"])
    expect(page.passages).to_have_count(200)
    admin_page.get_by_role("button", name=re.compile("Load more passages")).scroll_into_view_if_needed()
    expect(page.passages).to_have_count(400)
    expect(page.passage(400)).to_be_attached()


def test_a_link_to_a_late_passage_loads_and_marks_it(admin_page: Page, project: str, seeded: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    page = MeetingPage(admin_page)
    page.open(project, seeded["number"], "#p640")
    expect(page.passage(640)).to_be_visible()
    expect(page.passage(640)).to_have_class(re.compile(r"\bsp-transcript-current\b"))
    expect(page.passage(640)).to_be_focused()
    expect(page.passage(640)).to_be_in_viewport()
    # Everything before it is there: no gap.
    expect(page.passages).to_have_count(700)
    tracker.assert_no_errors()


def test_attach_an_issue_on_the_links_tab(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={"title": "Budget sync", "starts_at": "2026-11-21T09:00:00", "timezone": "UTC"},
    )
    assert resp.status_code == 201, resp.text
    issue = create_issue(api_client, project, "Prepare the budget table")
    page = MeetingPage(admin_page)
    page.open(project, resp.json()["number"])
    page.tab("links").click()
    expect(admin_page.get_by_test_id("meeting-links-empty")).to_be_visible()
    page.link_target.fill(issue["key"])
    page.link_target.press("Escape")
    page.link_submit.click()
    expect(page.links).to_have_count(1)
    expect(page.links.first).to_contain_text("Prepare the budget table")
    expect(admin_page.get_by_test_id("meeting-tab-links")).to_contain_text("1")
