"""E2E: follow mode and passage navigation load the transcript's next page.

A meeting with 700 passages one second apart (passage n starts at n - 1 s)
and a generated 700-second silent recording; the page shows 200 passages and
loads the rest 200 at a time. Playback is never waited for: the tests set the
player's ``currentTime`` and dispatch ``timeupdate``. Follow mode past the
loaded passages loads the next page, then marks the passage; a seek far ahead
loads every page up to the time; Down on the last loaded passage loads the
next page and moves on, and at the real end stays; the "load more" button
loads one page however often it is pressed, and its focus goes on to the
first new passage.
"""

from __future__ import annotations

import io
import wave

import httpx
import pytest
from playwright.sync_api import Page, Request, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.transcript_review_page import TranscriptReview

pytestmark = [pytest.mark.e2e]

PASSAGES = 700
SPEAKERS = ("Alex Kim", "Priya Nair")


def silence_wav(seconds: int) -> bytes:
    """A mono 8 kHz, 8-bit WAV of *seconds* of silence."""
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(1)
        handle.setframerate(8000)
        handle.writeframes(b"\x80" * 8000 * seconds)
    return out.getvalue()


def transcript(count: int) -> str:
    """*count* passages one second apart, two passages a turn."""
    lines = []
    for n in range(count):
        minutes, seconds = divmod(n, 60)
        hours, minutes = divmod(minutes, 60)
        speaker = SPEAKERS[(n // 2) % 2]
        lines.append(f"[{hours:02d}:{minutes:02d}:{seconds:02d}] {speaker}: Point {n + 1} of the plan.")
    return "\n".join(lines)


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "TPG")["key"]


@pytest.fixture
def meeting(api_client: httpx.Client, project: str) -> int:
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={
            "title": "Planning review",
            "starts_at": "2026-12-10T09:00:00",
            "timezone": "Asia/Bangkok",
            "status": "held",
        },
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    imported = api_client.post(base + "transcript/", json={"content": transcript(PASSAGES), "filename": "plan.txt"})
    assert imported.status_code == 201, imported.text
    uploaded = api_client.post(base + "media/", files={"file": ("plan.wav", silence_wav(PASSAGES), "audio/wav")})
    assert uploaded.status_code == 201, uploaded.text
    return number


def _open(admin_page: Page, project: str, meeting: int) -> TranscriptReview:
    page = TranscriptReview(admin_page)
    page.open(project, meeting)
    admin_page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').readyState >= 1")
    expect(page.passages).to_have_count(200)
    return page


@pytest.fixture
def review(admin_page: Page, project: str, meeting: int) -> TranscriptReview:
    return _open(admin_page, project, meeting)


@pytest.fixture
def review_unrevealed(admin_page: Page, project: str, meeting: int) -> TranscriptReview:
    """The page without IntersectionObserver: the "load more" item never loads by scrolling into view,
    so what loads a page in the test is the key or the player alone."""
    admin_page.add_init_script("delete window.IntersectionObserver;")
    return _open(admin_page, project, meeting)


def page_requests(page: Page) -> list[str]:
    """The URLs of the transcript partial's page requests, as they are sent."""
    seen: list[str] = []

    def record(request: Request) -> None:
        if "/transcript/?" in request.url and "page=" in request.url:
            seen.append(request.url)

    page.on("request", record)
    return seen


def focused_passage(page: Page) -> str | None:
    """The id of the passage that holds the focus, if one does."""
    return page.evaluate(
        "() => { const el = document.activeElement; return el && el.closest('[data-passage]') ? el.id : null; }"
    )


def test_the_next_page_rule(review: TranscriptReview) -> None:
    out = review.page.evaluate(
        """() => {
        const R = window.spTranscriptReview;
        const timed = R.timedPassages([{number: 1, start: 0, end: null}, {number: 2, start: 5, end: 9}]);
        return [R.needsNextPage(timed, 4.9), R.needsNextPage(timed, 5), R.needsNextPage(timed, 60),
                R.needsNextPage([], 60)];
    }"""
    )
    assert out == [False, True, True, False]


def test_follow_mode_past_the_loaded_passages_loads_the_next_page(review_unrevealed: TranscriptReview) -> None:
    review = review_unrevealed
    tracker = ConsoleErrorTracker().attach(review.page)
    asked = page_requests(review.page)
    review.play_at(150.5)
    expect(review.current()).to_have_id("p151")
    expect(review.passages).to_have_count(200)
    assert asked == []

    review.play_at(250.5)
    expect(review.current()).to_have_count(1)
    expect(review.current()).to_have_id("p251")
    expect(review.passages).to_have_count(400)
    expect(review.passage(251)).to_be_in_viewport()
    # Follow mode marks without taking the focus.
    assert focused_passage(review.page) is None
    # More timeupdates at the same time ask for nothing more.
    review.play_at(250.7)
    review.page.wait_for_timeout(300)
    expect(review.passages).to_have_count(400)
    assert len(asked) == 1, asked
    tracker.assert_no_errors()


def test_a_far_seek_loads_every_page_up_to_the_time(review: TranscriptReview) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    asked = page_requests(review.page)
    review.play_at(650.5)
    expect(review.current()).to_have_id("p651")
    expect(review.passages).to_have_count(PASSAGES)
    # Pages 2, 3 and 4, one request each.
    assert len(asked) == 3, asked
    expect(review.page.get_by_test_id("transcript-more")).to_have_count(0)
    # Back into the loaded part: nothing more to load.
    review.play_at(10.5)
    expect(review.current()).to_have_id("p11")
    assert len(asked) == 3, asked
    tracker.assert_no_errors()


def test_down_on_the_last_loaded_passage_loads_the_next_page(review_unrevealed: TranscriptReview) -> None:
    review = review_unrevealed
    tracker = ConsoleErrorTracker().attach(review.page)
    review.page.evaluate("() => { window.location.hash = '#p200'; }")
    expect(review.passage(200)).to_be_focused()
    review.page.keyboard.press("ArrowDown")
    expect(review.passages).to_have_count(400)
    expect(review.passage(201)).to_be_focused()
    expect(review.passage(201)).to_have_attribute("aria-current", "true")
    expect(review.passage(201)).to_be_in_viewport()
    review.page.keyboard.press("ArrowUp")
    expect(review.passage(200)).to_be_focused()

    # At the real end Down stays on the last passage and asks for nothing.
    review.page.evaluate("() => { window.location.hash = '#p700'; }")
    # A link to a late passage loads every page up to it (no IntersectionObserver needed).
    expect(review.passage(PASSAGES)).to_be_focused()
    expect(review.passages).to_have_count(PASSAGES)
    asked = page_requests(review.page)
    review.page.keyboard.press("ArrowDown")
    review.page.wait_for_timeout(300)
    expect(review.passage(PASSAGES)).to_be_focused()
    assert asked == []
    tracker.assert_no_errors()


def test_the_load_more_button_loads_one_page_and_moves_the_focus_on(review: TranscriptReview) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    asked = page_requests(review.page)
    button = review.page.get_by_test_id("transcript-more-button")
    button.focus()
    # Pressed twice before the page arrives, and follow mode wanting it too: one page.
    review.page.evaluate(
        """() => {
        const button = document.querySelector('[data-testid="transcript-more-button"]');
        button.click();
        button.click();
        const media = document.querySelector('[data-sp-transcript-player]');
        media.currentTime = 250.5;
        media.dispatchEvent(new Event('timeupdate'));
    }"""
    )
    expect(review.passages).to_have_count(400)
    expect(review.passage(201)).to_be_focused()
    expect(review.current()).to_have_id("p251")
    review.page.wait_for_timeout(300)
    expect(review.passages).to_have_count(400)
    assert len(asked) == 1, asked
    tracker.assert_no_errors()


def seek_and_tick(review: TranscriptReview, seconds: float) -> None:
    """Seek to *seconds*, wait until the element has seeked, then dispatch one timeupdate."""
    review.player.evaluate(
        """(el, s) => new Promise((done) => {
            el.addEventListener('seeked', () => { el.dispatchEvent(new Event('timeupdate')); done(); }, {once: true});
            el.currentTime = s;
        })""",
        seconds,
    )


def tick(review: TranscriptReview) -> None:
    """A timeupdate without a seek, as playback sends them."""
    review.player.evaluate("el => el.dispatchEvent(new Event('timeupdate'))")


def test_a_page_that_fails_is_asked_again_only_after_the_next_seek(review_unrevealed: TranscriptReview) -> None:
    review = review_unrevealed
    asked = page_requests(review.page)
    review.page.route("**/transcript/?page=2*", lambda route: route.abort())
    seek_and_tick(review, 250.5)
    expect(review.page.get_by_test_id("transcript-status")).to_contain_text("could not be loaded")
    expect(review.current()).to_have_count(0)
    for _ in range(4):
        tick(review)
    review.page.wait_for_timeout(300)
    assert len(asked) == 1, asked
    expect(review.passages).to_have_count(200)

    review.page.unroute("**/transcript/?page=2*")
    seek_and_tick(review, 260.5)
    expect(review.current()).to_have_id("p261")
    expect(review.passages).to_have_count(400)
    assert len(asked) == 2, asked
