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
from tests.e2e.pages.meeting_page import ImportDialog, MeetingForm, MeetingList, MeetingPage, SpeakerScreen
from tests.e2e.test_redaction_purge import _browser_headers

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


STREAM_URL = re.compile(r"/media/stream/$")


def _refuse_streams(page: Page, times: int) -> list[str]:
    """Answer the first *times* stream requests with the app's 429 ``media_streams_busy``; let the rest through."""
    refused: list[str] = []

    def handle(route) -> None:
        if len(refused) < times:
            refused.append(route.request.url)
            route.fulfill(
                status=429,
                headers={"Retry-After": "5"},
                content_type="application/json",
                body='{"errors": [{"code": "media_streams_busy", "message": "Too many recordings are open."}]}',
            )
        else:
            route.continue_()

    page.route(STREAM_URL, handle)
    return refused


def test_a_refused_recording_is_loaded_again(admin_page: Page, project: str, seeded: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    refused = _refuse_streams(admin_page, 1)
    page = MeetingPage(admin_page)
    page.open(project, seeded["number"])
    note = admin_page.get_by_test_id("player-retry")
    expect(note).to_contain_text("Trying again")
    expect(note).to_have_attribute("role", "status")
    admin_page.wait_for_function(
        "() => document.querySelector('[data-sp-transcript-player]').readyState >= 1", timeout=15_000
    )
    expect(note).to_be_empty()
    expect(admin_page.get_by_test_id("player-reload")).to_be_hidden()
    assert len(refused) == 1
    assert not tracker.page_errors


def test_a_recording_refused_every_time_says_why_after_three_tries(
    admin_page: Page, project: str, seeded: dict
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    refused = _refuse_streams(admin_page, 100)
    page = MeetingPage(admin_page)
    page.open(project, seeded["number"])
    note = admin_page.get_by_test_id("player-retry")
    expect(note).to_contain_text("Too many recordings are open in other tabs or apps", timeout=30_000)
    # The first load and three tries, then no more: nothing is asked again after the note.
    tried = len(refused)
    assert tried >= 4, refused
    admin_page.wait_for_timeout(6_000)
    assert len(refused) == tried, refused

    # Once a slot is free, "Try again" loads it.
    again = admin_page.get_by_test_id("player-reload")
    expect(again).to_be_visible()
    admin_page.unroute(STREAM_URL)
    again.click()
    admin_page.wait_for_function(
        "() => document.querySelector('[data-sp-transcript-player]').readyState >= 1", timeout=15_000
    )
    expect(note).to_be_empty()
    expect(again).to_be_hidden()
    assert not tracker.page_errors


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
    tracker = ConsoleErrorTracker().attach(admin_page)
    asked: list[str] = []
    admin_page.on("request", lambda r: asked.append(r.url) if "/issues/autocomplete/" in r.url else None)
    page = MeetingPage(admin_page)
    page.open(project, resp.json()["number"])
    page.tab("links").click()
    expect(admin_page.get_by_test_id("meeting-links-empty")).to_be_visible()
    # Focus with an empty field, then one letter: the picker does not ask the autocomplete (it refuses under two).
    page.link_target.focus()
    page.link_target.press_sequentially(issue["key"][0])
    admin_page.wait_for_timeout(400)
    assert asked == [], asked
    page.link_target.fill(issue["key"])
    expect(admin_page.locator("#sp-issue-sp-meeting-link-target-list [role=option]").first).to_contain_text(
        issue["key"]
    )
    assert asked and all("q=" in url for url in asked), asked
    page.link_target.press("Escape")
    page.link_submit.click()
    expect(page.links).to_have_count(1)
    expect(page.links.first).to_contain_text("Prepare the budget table")
    expect(admin_page.get_by_test_id("meeting-tab-links")).to_contain_text("1")
    tracker.assert_no_errors()


# ---------------------------------------------------------------------------
# Import dialog, speaker mapping, recording
# ---------------------------------------------------------------------------

DIARISED_VTT = (
    "WEBVTT\n\n"
    "00:00:01.000 --> 00:00:04.000\n<v SPEAKER_00>Shall we start with the delivery dates?</v>\n\n"
    "00:00:05.000 --> 00:00:08.000\n<v SPEAKER_01>The warehouse confirmed Tuesday.</v>\n\n"
    "00:00:09.000 --> 00:00:12.000\n<v SPEAKER_00>Then the pallets go out on Wednesday.</v>\n"
)


def _new_meeting(api_client: httpx.Client, project: str, title: str) -> int:
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={"title": title, "starts_at": "2026-11-24T09:00:00", "timezone": "Asia/Bangkok", "status": "held"},
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["number"])


def _seed_transcript(api_client: httpx.Client, base: str) -> None:
    resp = api_client.post(base + "transcript/", json={"content": transcript(3), "filename": "a.txt"})
    assert resp.status_code == 201, resp.text


def test_import_a_file_and_map_its_speakers(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    number = _new_meeting(api_client, project, "Logistics sync")
    page = MeetingPage(admin_page)
    page.open(project, number)
    dialog = ImportDialog(admin_page)
    dialog.open()
    expect(admin_page.locator("#sp-import-title")).to_be_focused()
    dialog.choose_file("logistics.vtt", DIARISED_VTT.encode())
    dialog.run_preview()
    expect(admin_page.get_by_test_id("import-passage-count")).to_have_text("3")
    expect(admin_page.get_by_test_id("import-speaker")).to_have_count(2)
    # Nothing is stored by the preview.
    assert api_client.get(f"/api/v1/projects/{project}/meetings/{number}/passages/").json()["total_count"] == 0
    dialog.submit.click()

    # Two diarisation labels are left unmapped: the speaker screen opens.
    expect(admin_page).to_have_url(re.compile(rf"/meetings/{number}/speakers/\?notice=imported$"))
    screen = SpeakerScreen(admin_page)
    expect(screen.rows).to_have_count(2)
    expect(admin_page.get_by_test_id("speaker-unmapped")).to_have_count(2)
    screen.map_to("SPEAKER_00", "E2E Admin", "E2E Admin")
    expect(screen.row("SPEAKER_00").get_by_test_id("speaker-name")).to_have_text("E2E Admin")
    screen.map_to("SPEAKER_01", "Napat Srisuk", "New external person")
    expect(screen.row("SPEAKER_01").get_by_test_id("speaker-name")).to_have_text("Napat Srisuk")
    expect(admin_page.get_by_test_id("speaker-unmapped")).to_have_count(0)

    page.open(project, number)
    expect(page.passages).to_have_count(3)
    expect(page.passage(1).get_by_test_id("transcript-speaker")).to_have_text("E2E Admin")
    expect(page.passage(2).get_by_test_id("transcript-speaker")).to_have_text("Napat Srisuk")
    tracker.assert_no_errors()


def test_paste_plain_text_and_import(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    number = _new_meeting(api_client, project, "Budget call")
    page = MeetingPage(admin_page)
    page.open(project, number)
    dialog = ImportDialog(admin_page)
    dialog.open()
    dialog.paste.check()
    dialog.content.fill("E2E Admin: The budget table is ready.\nE2E Admin: I will send it today.")
    dialog.run_preview()
    expect(admin_page.get_by_test_id("import-format-found")).to_have_text("Plain text")
    # Editing the text drops the report, so Import always imports what was previewed.
    dialog.content.press("End")
    dialog.content.type(" Thanks.")
    expect(dialog.submit).to_have_count(0)
    dialog.run_preview()
    dialog.submit.click()
    # The admin is no member of the project, so the label stays unmapped: the speaker screen opens.
    expect(admin_page).to_have_url(re.compile(rf"/meetings/{number}/speakers/\?notice=imported$"))
    expect(SpeakerScreen(admin_page).row("E2E Admin").get_by_test_id("speaker-unmapped")).to_be_visible()
    page.open(project, number)
    expect(page.passages).to_have_count(2)
    expect(page.passage(2)).to_contain_text("I will send it today. Thanks.")


def test_replacing_a_linked_transcript_asks_first(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    number = _new_meeting(api_client, project, "Supplier review")
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    _seed_transcript(api_client, base)
    issue = create_issue(api_client, project, "Confirm the supplier dates")
    linked = api_client.post(base + "passage-links/", json={"target": issue["key"], "parts": [{"from": 1}]})
    assert linked.status_code == 201, linked.text

    page = MeetingPage(admin_page)
    page.open(project, number)
    dialog = ImportDialog(admin_page)
    dialog.open()
    dialog.choose_file("again.vtt", DIARISED_VTT.encode())
    dialog.run_preview()
    expect(admin_page.get_by_test_id("import-links-warning")).to_be_visible()
    history_warning = admin_page.get_by_test_id("import-history-warning")
    expect(history_warning).to_be_visible()
    expect(dialog.confirm_redactions).to_have_count(0)
    # Import waits for the links to be confirmed.
    expect(dialog.submit).to_be_disabled()
    # Adding after the transcript keeps the links: nothing to confirm.
    admin_page.get_by_test_id("import-mode-append").check()
    expect(dialog.confirm_links).to_be_hidden()
    expect(history_warning).to_be_hidden()
    expect(dialog.submit).to_be_enabled()
    admin_page.get_by_test_id("import-mode-replace").check()
    expect(history_warning).to_be_visible()
    expect(dialog.submit).to_be_disabled()
    dialog.confirm_links.check()
    expect(dialog.submit).to_be_enabled()
    dialog.submit.click()
    expect(admin_page).to_have_url(re.compile(rf"/meetings/{number}/speakers/"))
    assert api_client.get(base + "passages/").json()["total_count"] == 3
    assert api_client.get(base + "passages/").json()["items"][0]["text"] == "Shall we start with the delivery dates?"
    assert api_client.get(base + "passage-links/").json()["items"] == []


def test_links_and_redactions_are_confirmed_one_by_one(
    admin_page: Page, api_client: httpx.Client, project: str
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    number = _new_meeting(api_client, project, "Vendor sync")
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    _seed_transcript(api_client, base)
    issue = create_issue(api_client, project, "Check the vendor contract")
    linked = api_client.post(base + "passage-links/", json={"target": issue["key"], "parts": [{"from": 1}]})
    assert linked.status_code == 201, linked.text
    # Redacting is a person's act at a browser: the page's own session, not the admin's login token.
    redacted = admin_page.request.post(base + "passages/2/redact/", data={}, headers=_browser_headers(admin_page))
    assert redacted.status == 200, redacted.text()

    page = MeetingPage(admin_page)
    page.open(project, number)
    dialog = ImportDialog(admin_page)
    dialog.open()
    dialog.choose_file("again.vtt", DIARISED_VTT.encode())
    dialog.run_preview()
    expect(dialog.confirm_links).to_be_visible()
    expect(dialog.confirm_redactions).to_be_visible()
    expect(dialog.submit).to_be_disabled()
    # One confirmation never stands in for the other.
    dialog.confirm_redactions.check()
    expect(dialog.submit).to_be_disabled()
    dialog.confirm_redactions.uncheck()
    dialog.confirm_links.check()
    expect(dialog.submit).to_be_disabled()
    # Adding after it: only the redactions are asked about.
    admin_page.get_by_test_id("import-mode-append").check()
    expect(dialog.confirm_links).to_be_hidden()
    expect(dialog.submit).to_be_disabled()
    admin_page.get_by_test_id("import-mode-replace").check()
    dialog.confirm_redactions.check()
    expect(dialog.submit).to_be_enabled()
    dialog.submit.click()
    expect(admin_page).to_have_url(re.compile(rf"/meetings/{number}/speakers/"))
    texts = [p["text"] for p in api_client.get(base + "passages/").json()["items"]]
    assert texts == [
        "Shall we start with the delivery dates?",
        "The warehouse confirmed Tuesday.",
        "Then the pallets go out on Wednesday.",
    ]
    assert api_client.get(base + "passage-links/").json()["items"] == []
    tracker.assert_no_errors()


def test_the_dialog_works_from_the_keyboard(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    number = _new_meeting(api_client, project, "Keyboard check")
    page = MeetingPage(admin_page)
    page.open(project, number)
    opener = admin_page.get_by_test_id("transcript-import-open")
    opener.focus()
    admin_page.keyboard.press("Enter")
    expect(admin_page.locator("#sp-import-title")).to_be_focused()
    admin_page.keyboard.press("Tab")
    expect(admin_page.locator("[data-close-modal='sp-import-dialog']").first).to_be_focused()
    admin_page.keyboard.press("Escape")
    expect(admin_page.get_by_test_id("import-dialog")).to_be_hidden()
    expect(opener).to_be_focused()


def test_upload_and_delete_a_recording(admin_page: Page, api_client: httpx.Client, project: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    number = _new_meeting(api_client, project, "Recording check")
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    _seed_transcript(api_client, base)
    page = MeetingPage(admin_page)
    page.open(project, number)
    control = admin_page.get_by_test_id("media-control")
    expect(control).to_contain_text("up to 500 MB")
    expect(admin_page.get_by_test_id("media-none")).to_be_visible()

    with admin_page.expect_file_chooser() as chooser:
        admin_page.get_by_test_id("media-file").click()
    chooser.value.set_files({"name": "check.wav", "mimeType": "audio/wav", "buffer": silence_wav(2)})
    admin_page.get_by_test_id("media-upload").click()
    expect(admin_page.get_by_test_id("media-current")).to_contain_text("check.wav")
    expect(admin_page.get_by_test_id("meeting-player")).to_be_visible()

    admin_page.once("dialog", lambda d: d.accept() if "transcript and its times stay" in d.message else d.dismiss())
    admin_page.get_by_test_id("media-delete").click()
    expect(admin_page.get_by_test_id("media-none")).to_be_visible()
    expect(admin_page.get_by_test_id("meeting-media-deleted")).to_contain_text("The transcript stays")
    expect(page.passages).to_have_count(3)
    tracker.assert_no_errors()


def test_a_recording_over_the_limit_is_refused_in_place(
    admin_page: Page, api_client: httpx.Client, project: str
) -> None:
    number = _new_meeting(api_client, project, "Limit check")
    page = MeetingPage(admin_page)
    page.open(project, number)
    # The limit is read from the page: lower it there, so a small file stands for a huge one.
    admin_page.get_by_test_id("media-control").evaluate("el => el.setAttribute('data-max-bytes', '1000')")
    admin_page.evaluate("() => { window.__sp_marker = 1; }")
    with admin_page.expect_file_chooser() as chooser:
        admin_page.get_by_test_id("media-file").click()
    chooser.value.set_files({"name": "big.wav", "mimeType": "audio/wav", "buffer": silence_wav(1)})
    admin_page.get_by_test_id("media-upload").click()
    expect(admin_page.get_by_test_id("media-error")).to_contain_text("at most 500 MB")
    # No reload happened, and nothing was uploaded.
    assert admin_page.evaluate("() => window.__sp_marker") == 1
    assert api_client.get(f"/api/v1/projects/{project}/meetings/{number}/").json()["media"] is None
