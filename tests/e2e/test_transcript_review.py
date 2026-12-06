"""E2E: reviewing a meeting transcript on the meeting page.

A meeting with a generated 20-second silent recording and a matching
transcript of five passages (0-4 s, 4-10 s, 10-14 s, 14-18 s, 18-20 s).
Playback is never waited for: the tests set the player's ``currentTime``
and dispatch ``timeupdate``. Every save is checked by reloading the page and
reading the text, not by the absence of an error. The pure rules of the
module (passage lookup for a time, shortcut filtering while typing) run in
the page through ``window.spTranscriptReview`` (the frontend has no
JavaScript test runner).
"""

from __future__ import annotations

import io
import re
import sys
import wave
from collections.abc import Generator

import httpx
import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.transcript_review_page import TranscriptReview

pytestmark = [pytest.mark.e2e]

CUES = (
    (0, 4, "Alex Kim", "Good morning everyone."),
    (4, 10, "Priya Nair", "The build is green."),
    (10, 14, "Alex Kim", "We ship on Friday. Tests first."),
    (14, 18, "Priya Nair", "Agreed."),
    (18, 20, "Alex Kim", "Thanks, see you Monday."),
)


#: The key that moves a textarea's caret to the start of its text (Home does not, on macOS).
TEXT_START = "Meta+ArrowUp" if sys.platform == "darwin" else "Control+Home"


def silence_wav(seconds: int) -> bytes:
    """A mono 8 kHz, 8-bit WAV of *seconds* of silence."""
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(1)
        handle.setframerate(8000)
        handle.writeframes(b"\x80" * 8000 * seconds)
    return out.getvalue()


def vtt() -> str:
    return "WEBVTT\n\n" + "".join(
        f"00:00:{start:02d}.000 --> 00:00:{end:02d}.000\n<v {who}>{text}</v>\n\n" for start, end, who, text in CUES
    )


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "TRV")["key"]


def _meeting(api_client: httpx.Client, project: str, *, media: bool) -> int:
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={
            "title": "Release review",
            "starts_at": "2026-12-03T10:00:00",
            "timezone": "Asia/Bangkok",
            "status": "held",
        },
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    imported = api_client.post(base + "transcript/", json={"content": vtt(), "filename": "review.vtt"})
    assert imported.status_code == 201, imported.text
    if media:
        uploaded = api_client.post(base + "media/", files={"file": ("review.wav", silence_wav(20), "audio/wav")})
        assert uploaded.status_code == 201, uploaded.text
    return number


@pytest.fixture
def meeting(api_client: httpx.Client, project: str) -> int:
    return _meeting(api_client, project, media=True)


@pytest.fixture
def review(admin_page: Page, project: str, meeting: int) -> TranscriptReview:
    page = TranscriptReview(admin_page)
    page.open(project, meeting)
    admin_page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').readyState >= 1")
    return page


@pytest.fixture
def second_context(browser: Browser, e2e_server: str, _admin_auth: tuple[str, list[dict]]) -> Generator[BrowserContext]:
    """Another browser, signed in as the same person: the second editor of the conflict test."""
    context = browser.new_context(base_url=e2e_server)
    context.add_cookies(_admin_auth[1])
    yield context
    context.close()


def test_the_pure_rules(review: TranscriptReview) -> None:
    out = review.page.evaluate(
        """() => {
        const R = window.spTranscriptReview;
        const timed = R.timedPassages([
            {number: 1, start: 0, end: 4}, {number: 2, start: null, end: null},
            {number: 3, start: 10, end: 14}, {number: 4, start: 4, end: 10},
        ]);
        const at = (s) => { const i = R.passageAt(timed, s); return i < 0 ? null : timed[i].number; };
        const kind = (html) => {
            const d = document.createElement('div');
            d.innerHTML = html;
            return R.targetKind(d.firstChild);
        };
        const key = (k, kindOf, mods = {}) => R.shortcutFor({key: k, ...mods}, kindOf);
        return {
            order: timed.map((p) => p.number),
            before: R.passageAt(R.timedPassages([{number: 1, start: 2, end: 4}]), 1),
            at0: at(0), at5: at(5), at12: at(12), at13999: at(13.999), after: at(14), none: R.passageAt([], 3),
            gap: at(12.5),
            kinds: [kind('<input type="text">'), kind('<textarea></textarea>'), kind('<select></select>'),
                    kind('<button></button>'), kind('<input type="checkbox">'), kind('<li></li>'),
                    kind('<div contenteditable="true"></div>'), kind('<video></video>'),
                    kind('<input type="range">')],
            typingSpace: key(' ', 'typing'), typingUp: key('ArrowUp', 'typing'), typingEnter: key('Enter', 'typing'),
            typingSave: key('Enter', 'typing', {ctrlKey: true}),
            typingSplit: key('S', 'typing', {ctrlKey: true, shiftKey: true}),
            typingMerge: key('M', 'typing', {ctrlKey: true, shiftKey: true}),
            typingEsc: key('Escape', 'typing'),
            buttonSpace: key(' ', 'control'), buttonDown: key('ArrowDown', 'control'),
            space: key(' ', 'other'), down: key('ArrowDown', 'other'), enter: key('Enter', 'other'),
            help: key('?', 'other', {shiftKey: true}), ctrlS: key('s', 'other', {ctrlKey: true}),
            composing: key('Enter', 'other', {isComposing: true}),
            emoji: R.codePoints('a👍🏽b', 5), thai: R.codePoints('น้ำ ดี', 4),
            clock: [R.clockText(0), R.clockText(65.9), R.clockText(3725)],
            fill: R.fill('Split into passages %(first)s and %(second)s.', {first: 3, second: 6}),
        };
    }"""
    )
    assert out["order"] == [1, 4, 3]
    assert out["before"] == -1 and out["none"] == -1
    assert (out["at0"], out["at5"], out["at12"], out["at13999"], out["after"]) == (1, 4, 3, 3, None)
    assert out["gap"] == 3
    assert out["kinds"] == ["typing", "typing", "typing", "control", "control", "other", "typing", "typing", "typing"]
    assert [out[k] for k in ("typingSpace", "typingUp", "typingEnter")] == [None, None, None]
    assert [out[k] for k in ("typingSave", "typingSplit", "typingMerge", "typingEsc")] == [
        "save",
        "split",
        "merge",
        "cancel",
    ]
    assert (out["buttonSpace"], out["buttonDown"]) == (None, "next")
    assert (out["space"], out["down"], out["enter"], out["help"], out["ctrlS"]) == (
        "play",
        "next",
        "edit",
        "help",
        None,
    )
    assert out["composing"] is None
    assert (out["emoji"], out["thai"]) == (3, 4)
    assert out["clock"] == ["0:00", "1:05", "1:02:05"]
    assert out["fill"] == "Split into passages 3 and 6."


def test_playing_follows_the_transcript(review: TranscriptReview) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    review.play_at(12)
    expect(review.current()).to_have_count(1)
    expect(review.current()).to_have_id("p3")
    expect(review.time).to_contain_text("0:12")
    review.play_at(2)
    expect(review.current()).to_have_id("p1")
    review.play_at(7)
    expect(review.current()).to_have_id("p2")
    # Back 5 s and the speed act on the element itself.
    review.back.click()
    assert abs(float(review.player.evaluate("el => el.currentTime")) - 2) < 0.1
    review.speed.select_option("1.5")
    assert review.player.evaluate("el => el.playbackRate") == 1.5
    tracker.assert_no_errors()


def test_edit_with_ctrl_enter_saves_and_the_history_shows_it(
    review: TranscriptReview, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    review.start_review()
    review.edit(3)
    review.text.fill("We ship on Monday. Tests first.")
    review.text.press("Control+Enter")
    expect(review.editor).to_have_count(0)
    expect(review.text_of(3)).to_have_text("We ship on Monday. Tests first.")
    expect(review.message).to_have_text("Saved.")

    review.open(project, meeting)
    expect(review.text_of(3)).to_have_text("We ship on Monday. Tests first.")
    review.open(project, meeting, "?tab=history")
    first = review.history_rows.first
    expect(first).to_have_attribute("data-action", "edit_text")
    expect(first.locator(".sp-history-del")).to_contain_text("Friday")
    expect(first.locator(".sp-history-ins")).to_contain_text("Monday")
    expect(first.get_by_test_id("history-who")).not_to_be_empty()
    tracker.assert_no_errors()


def test_split_at_the_cursor_and_merge_back(review: TranscriptReview, project: str, meeting: int) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    review.start_review()
    review.edit(3)
    review.text.evaluate("el => el.setSelectionRange(18, 18)")
    review.split.click()
    expect(review.passages).to_have_count(6)
    expect(review.text_of(3)).to_have_text("We ship on Friday.")
    second = review.passages.nth(3)
    expect(second.get_by_test_id("transcript-text")).to_have_text("Tests first.")
    expect(review.message).to_contain_text("Split into passages 3 and")
    # Both parts are editable at once.
    new_number = int(second.get_attribute("data-passage") or 0)
    review.edit(new_number)
    review.text.fill("Tests come first.")
    review.save.click()
    expect(review.text_of(new_number)).to_have_text("Tests come first.")

    review.tool(3, "merge").click()
    expect(review.passages).to_have_count(5)
    expect(review.text_of(3)).to_have_text("We ship on Friday. Tests come first.")
    review.open(project, meeting)
    assert review.texts()[2] == "We ship on Friday. Tests come first."
    tracker.assert_no_errors()


def test_split_while_playing_sends_the_time(
    review: TranscriptReview, api_client: httpx.Client, project: str, meeting: int
) -> None:
    review.start_review()
    review.player.evaluate("el => { el.muted = true; return el.play(); }")
    review.player.evaluate("el => { el.currentTime = 12; }")
    review.edit(3)
    review.text.evaluate("el => el.setSelectionRange(18, 18)")
    review.split.click()
    expect(review.passages).to_have_count(6)
    review.player.evaluate("el => el.pause()")
    items = api_client.get(f"/api/v1/projects/{project}/meetings/{meeting}/passages/").json()["items"]
    first, second = items[2], items[3]
    assert first["end_ms"] == second["start_ms"]
    assert 12_000 <= first["end_ms"] <= 13_500, first


def test_keyboard_only_edit_split_merge_and_three_history_entries(
    review: TranscriptReview, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    page = review.page
    review.toggle.focus()
    page.keyboard.press("Enter")
    expect(review.toggle).to_have_attribute("aria-pressed", "true")
    # Down from nowhere goes to the first passage; Enter edits it.
    page.keyboard.press("ArrowDown")
    expect(review.current()).to_have_id("p1")
    page.keyboard.press("Enter")
    expect(review.text).to_be_focused()
    # Typing a space or an arrow stays in the field.
    page.keyboard.press("End")
    page.keyboard.type(" Welcome")
    page.keyboard.press("Control+Enter")
    expect(review.text_of(1)).to_have_text("Good morning everyone. Welcome")
    expect(review.passage(1)).to_be_focused()

    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    expect(review.current()).to_have_id("p3")
    page.keyboard.press("Enter")
    page.keyboard.press(TEXT_START)
    for _ in range(18):
        page.keyboard.press("ArrowRight")
    page.keyboard.press("Control+Shift+S")
    expect(review.passages).to_have_count(6)
    expect(review.text_of(3)).to_have_text("We ship on Friday.")
    expect(review.current()).to_have_id("p3")
    page.keyboard.press("Control+Shift+M")
    expect(review.passages).to_have_count(5)
    expect(review.text_of(3)).to_have_text("We ship on Friday. Tests first.")

    # Escape leaves an edit without saving (after asking, since text was typed).
    page.keyboard.press("Enter")
    page.keyboard.type(" unsaved")
    page.once("dialog", lambda dialog: dialog.accept())
    page.keyboard.press("Escape")
    expect(review.editor).to_have_count(0)
    expect(review.text_of(3)).to_have_text("We ship on Friday. Tests first.")

    # ? shows the shortcut list, Escape hides it.
    page.keyboard.press("?")
    expect(review.keys).to_be_visible()
    page.keyboard.press("Escape")
    expect(review.keys).to_be_hidden()

    review.open(project, meeting, "?tab=history")
    assert review.history_actions()[:3] == ["merge", "split", "edit_text"]
    review.open(project, meeting, "?tab=history&passage=3")
    assert review.history_actions()[:2] == ["merge", "split"]
    tracker.assert_no_errors()


def test_space_plays_and_pauses_but_not_while_typing(review: TranscriptReview) -> None:
    review.start_review()
    review.passage(2).focus()
    review.page.keyboard.press("Space")
    review.page.wait_for_function("() => !document.querySelector('[data-sp-transcript-player]').paused")
    review.page.keyboard.press("Space")
    review.page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').paused")
    review.edit(2)
    review.page.keyboard.press("Space")
    assert review.player.evaluate("el => el.paused") is True
    expect(review.text).to_have_value("The build is green. ")


def test_verify_updates_the_header_and_an_edit_takes_it_back(
    review: TranscriptReview, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    expect(review.badge).to_have_text("Not verified")
    review.verify.click()
    expect(review.badge).to_have_text("Verified")
    expect(review.verified_by).to_have_text(re.compile(r"Verified by .+ on .*\d.*\d{4}$"))
    expect(review.unverify).to_be_visible()
    expect(review.verify).to_be_hidden()

    review.start_review()
    review.edit(4)
    review.text.fill("Agreed, Friday it is.")
    review.save.click()
    expect(review.badge).to_have_text("Not verified")
    expect(review.verified_by).to_be_hidden()
    expect(review.verify).to_be_visible()
    review.open(project, meeting)
    expect(review.badge).to_have_text("Not verified")

    review.verify.click()
    expect(review.badge).to_have_text("Verified")
    review.unverify.click()
    expect(review.badge).to_have_text("Not verified")
    review.open(project, meeting)
    expect(review.badge).to_have_text("Not verified")
    tracker.assert_no_errors()


def test_a_second_browser_saving_first_gets_a_conflict_and_loses_nothing(
    review: TranscriptReview, second_context: BrowserContext, project: str, meeting: int
) -> None:
    other = TranscriptReview(second_context.new_page())
    other.open(project, meeting)
    review.start_review()
    other.start_review()
    review.edit(2)
    other.edit(2)

    other.text.fill("The build is red.")
    other.save.click()
    expect(other.text_of(2)).to_have_text("The build is red.")

    review.text.fill("The build is green on every branch.")
    review.save.click()
    expect(review.conflict).to_be_visible()
    expect(review.text).to_have_value("The build is green on every branch.")
    expect(review.text_of(2)).to_have_text("The build is red.")
    expect(review.message).to_contain_text("Someone else changed this passage")

    review.save.click()
    expect(review.editor).to_have_count(0)
    expect(review.text_of(2)).to_have_text("The build is green on every branch.")
    review.open(project, meeting)
    expect(review.text_of(2)).to_have_text("The build is green on every branch.")


def test_a_conflict_keeps_only_what_the_reader_changed(
    review: TranscriptReview, second_context: BrowserContext, project: str, meeting: int
) -> None:
    """A changes the speaker, B the text: A's save after the conflict keeps B's text."""
    other = TranscriptReview(second_context.new_page())
    other.open(project, meeting)
    review.start_review()
    other.start_review()
    review.edit(2)
    other.edit(2)
    other.text.fill("The build is red.")
    other.save.click()
    expect(other.text_of(2)).to_have_text("The build is red.")

    review.speaker.select_option(label="Alex Kim")
    review.save.click()
    expect(review.conflict).to_be_visible()
    expect(review.text).to_have_value("The build is red.")
    expect(review.speaker.locator("option:checked")).to_have_text("Alex Kim")
    review.save.click()
    expect(review.editor).to_have_count(0)
    review.open(project, meeting)
    expect(review.text_of(2)).to_have_text("The build is red.")
    expect(review.passage(2).get_by_test_id("transcript-speaker")).to_have_text("Alex Kim")


def test_a_split_after_someone_else_saved_asks_to_split_again(
    review: TranscriptReview, api_client: httpx.Client, project: str, meeting: int
) -> None:
    review.start_review()
    review.edit(3)
    base = f"/api/v1/projects/{project}/meetings/{meeting}/passages/"
    lock = next(p["lock_version"] for p in api_client.get(base).json()["items"] if p["number"] == 3)
    changed = api_client.patch(f"{base}3/", json={"text": "We ship on Monday. Tests first.", "lock_version": lock})
    assert changed.status_code == 200, changed.text
    review.text.evaluate("el => el.setSelectionRange(18, 18)")
    review.split.click()
    expect(review.message).to_contain_text("split again")
    expect(review.editor).to_have_count(0)
    expect(review.passages).to_have_count(5)
    expect(review.text_of(3)).to_have_text("We ship on Monday. Tests first.")


def test_escape_asks_before_discarding_an_edit(review: TranscriptReview) -> None:
    review.start_review()
    review.edit(2)
    review.text.fill("Half typed")
    review.page.once("dialog", lambda dialog: dialog.dismiss())
    review.text.press("Escape")
    expect(review.text).to_have_value("Half typed")
    review.page.once("dialog", lambda dialog: dialog.accept())
    review.text.press("Escape")
    expect(review.editor).to_have_count(0)
    expect(review.text_of(2)).to_have_text("The build is green.")


def test_a_new_speaker_label_and_delete(review: TranscriptReview, project: str, meeting: int) -> None:
    review.start_review()
    review.edit(4)
    review.speaker.select_option("new")
    review.new_label.fill("Somchai Wong")
    review.save.click()
    expect(review.passage(4).get_by_test_id("transcript-speaker")).to_have_text("Somchai Wong")
    review.edit(4)
    expect(review.speaker.locator("option:checked")).to_have_text("Somchai Wong")
    review.page.get_by_test_id("review-cancel").click()

    review.page.once("dialog", lambda dialog: dialog.accept())
    review.tool(5, "delete").click()
    expect(review.passages).to_have_count(4)
    review.open(project, meeting)
    expect(review.passages).to_have_count(4)
    expect(review.passage(4).get_by_test_id("transcript-speaker")).to_have_text("Somchai Wong")


def test_without_media_the_tools_work_without_the_player(
    admin_page: Page, api_client: httpx.Client, project: str
) -> None:
    number = _meeting(api_client, project, media=False)
    review = TranscriptReview(admin_page)
    review.open(project, number)
    expect(review.bar).to_have_count(0)
    review.start_review()
    review.edit(2)
    review.text.fill("The build is green again.")
    review.text.press("Control+Enter")
    expect(review.text_of(2)).to_have_text("The build is green again.")
    review.open(project, number)
    expect(review.text_of(2)).to_have_text("The build is green again.")


def test_a_non_member_gets_no_meeting_and_no_review_toggle(
    auth_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    """The regular user is no member of the project: the meeting is not there for them at all (a viewer's
    page without review controls is covered by tests/integration/test_meeting_review_pages.py)."""
    resp = auth_page.goto(f"/projects/{project}/meetings/{meeting}/")
    assert resp is not None and resp.status == 404
    expect(auth_page.get_by_test_id("review-toggle")).to_have_count(0)
