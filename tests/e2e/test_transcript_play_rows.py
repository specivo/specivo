"""E2E: the play button and click-to-jump on every passage, and the played / current / upcoming marks.

The same meeting as tests/e2e/test_transcript_review.py: a generated 20-second silent recording and
five passages (0-4 s, 4-10 s, 10-14 s, 14-18 s, 18-20 s). Playback is never waited for: a jump is read
from the player's ``currentTime``, and the marks are moved by setting ``currentTime`` and dispatching
``timeupdate``.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.transcript_review_page import TranscriptReview
from tests.e2e.test_transcript_review import CUES, _meeting

pytestmark = [pytest.mark.e2e]


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "TPR")["key"]


@pytest.fixture
def meeting(api_client: httpx.Client, project: str) -> int:
    return _meeting(api_client, project, media=True)


def _ready(page: Page) -> None:
    page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').readyState >= 1")
    # Muted, so a jump that starts playing makes no sound on the machine running the tests.
    page.locator("[data-sp-transcript-player]").evaluate("el => { el.muted = true; }")


@pytest.fixture
def review(admin_page: Page, project: str, meeting: int) -> TranscriptReview:
    page = TranscriptReview(admin_page)
    page.open(project, meeting)
    _ready(admin_page)
    return page


def _now(review: TranscriptReview) -> float:
    return float(review.player.evaluate("el => el.currentTime"))


def _reset(review: TranscriptReview) -> None:
    review.player.evaluate("el => { el.pause(); el.currentTime = 0; }")


def _play_button(review: TranscriptReview, number: int):
    return review.passage(number).get_by_test_id("transcript-time")


def test_every_passage_has_a_labelled_play_button_that_plays_from_it(review: TranscriptReview) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    expect(review.passages).to_have_count(len(CUES))
    for number, (start, *_rest) in enumerate(CUES, start=1):
        button = _play_button(review, number)
        expect(button).to_have_attribute("aria-label", f"Play from 0:{start:02d}")
        expect(button).to_have_text(f"0:{start:02d}")
    _play_button(review, 3).click()
    expect(review.current()).to_have_id("p3")
    assert abs(_now(review) - 10) < 0.5
    assert review.page.url.endswith("#p3")
    tracker.assert_no_errors()


def test_a_click_on_the_row_plays_from_that_passage(review: TranscriptReview) -> None:
    tracker = ConsoleErrorTracker().attach(review.page)
    expect(review.page.get_by_test_id("player-row-hint")).to_have_text("Click a row to jump")
    review.text_of(4).click()
    expect(review.current()).to_have_id("p4")
    assert abs(_now(review) - 14) < 0.5
    assert review.page.url.endswith("#p4")
    # The speaker column of the row jumps too.
    _reset(review)
    review.passage(2).get_by_test_id("transcript-speaker").click()
    assert abs(_now(review) - 4) < 0.5
    tracker.assert_no_errors()


def test_no_jump_in_review_mode_on_controls_with_modifiers_or_a_text_selection(review: TranscriptReview) -> None:
    page = review.page
    hint = page.get_by_test_id("player-row-hint")
    # Review mode: a click on the row is the reviewer's, and the hint goes.
    review.start_review()
    expect(hint).to_be_hidden()
    review.text_of(2).click()
    assert _now(review) == 0
    review.toggle.click()
    expect(hint).to_be_visible()
    # A control inside the row: the passage menu opens, nothing plays.
    review.passage(2).get_by_test_id("passage-menu").click()
    assert _now(review) == 0
    page.keyboard.press("Escape")
    # Shift+click extends the passage selection; Ctrl+click adds to it.
    review.text_of(3).click(modifiers=["Shift"])
    review.text_of(4).click(modifiers=["Control"])
    assert _now(review) == 0
    page.keyboard.press("Escape")
    # A drag over the words selects them and does not jump.
    box = review.text_of(5).bounding_box()
    assert box
    page.mouse.move(box["x"] + 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] - 2, box["y"] + box["height"] / 2, steps=5)
    page.mouse.up()
    assert page.evaluate("() => String(window.getSelection())").strip()
    assert _now(review) == 0
    # The click that clears that selection does not jump either; the next one does.
    review.text_of(1).click()
    assert _now(review) == 0
    review.text_of(5).click()
    assert abs(_now(review) - 18) < 0.5


MARKS = """() => Array.from(document.querySelectorAll('.sp-transcript-passage')).map((item) => {
    const play = item.querySelector('.sp-transcript-play');
    return {
        id: item.id,
        now: item.classList.contains('sp-transcript-now'),
        current: item.getAttribute('aria-current') === 'true',
        check: getComputedStyle(play, '::after').content !== 'none',
        text: getComputedStyle(item.querySelector('.sp-transcript-text')).color,
        fill: getComputedStyle(play).backgroundColor,
    };
})"""


def test_played_current_and_upcoming_passages_are_told_apart(review: TranscriptReview) -> None:
    legend = review.page.get_by_test_id("player-key").get_by_role("listitem")
    expect(legend).to_have_text(["Played", "Current passage", "Upcoming"])
    # Before playback no passage is played or upcoming.
    before = review.page.evaluate(MARKS)
    assert not any(row["check"] or row["now"] for row in before)
    review.play_at(12)
    expect(review.current()).to_have_id("p3")
    marks = {row["id"]: row for row in review.page.evaluate(MARKS)}
    played, current, upcoming = [marks["p1"], marks["p2"]], marks["p3"], [marks["p4"], marks["p5"]]
    # Played: a check on the button (a shape, not only a colour) and faded text.
    assert all(row["check"] for row in played)
    assert not current["check"] and not any(row["check"] for row in upcoming)
    assert played[0]["text"] != upcoming[0]["text"]
    # Current: aria-current and a filled button; upcoming passages keep the plain button.
    assert current["now"] and current["current"]
    assert current["fill"] != upcoming[0]["fill"]
    assert not any(row["current"] for row in played + upcoming)
    # The marks move with the playback position, back as well as forward.
    review.play_at(2)
    marks = {row["id"]: row for row in review.page.evaluate(MARKS)}
    assert marks["p1"]["now"] and not any(marks[f"p{n}"]["check"] for n in range(1, 6))


def test_moving_the_current_passage_keeps_the_playback_position(review: TranscriptReview) -> None:
    review.play_at(12)
    # Down moves the current passage (and aria-current); the marks stay at the playback position.
    review.passage(3).focus()
    review.page.keyboard.press("ArrowDown")
    expect(review.current()).to_have_id("p4")
    marks = {row["id"]: row for row in review.page.evaluate(MARKS)}
    assert marks["p3"]["now"] and marks["p2"]["check"] and not marks["p4"]["check"]


def test_without_a_recording_there_is_no_play_button_key_or_jump(
    admin_page: Page, api_client: httpx.Client, project: str
) -> None:
    number = _meeting(api_client, project, media=False)
    review = TranscriptReview(admin_page)
    review.open(project, number)
    expect(review.passages).to_have_count(len(CUES))
    expect(admin_page.locator(".sp-transcript-play")).to_have_count(0)
    expect(admin_page.get_by_test_id("player-key")).to_have_count(0)
    expect(_play_button(review, 2)).to_have_attribute("aria-label", "Passage at 0:04")
    review.text_of(2).click()
    assert not admin_page.url.endswith("#p2")


@pytest.mark.parametrize("width", [375, 768, 1024, 1440])
def test_no_horizontal_overflow_while_playing(admin_page: Page, project: str, meeting: int, width: int) -> None:
    admin_page.set_viewport_size({"width": width, "height": 900})
    review = TranscriptReview(admin_page)
    review.open(project, meeting)
    _ready(admin_page)
    review.play_at(12)
    expect(review.current()).to_have_id("p3")
    overflow = admin_page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, f"{overflow}px of horizontal overflow at {width}px"
    for selector in (".sp-player-key", ".sp-transcript-play", ".sp-player-bar .sp-btn"):
        rights = admin_page.eval_on_selector_all(selector, "els => els.map((el) => el.getBoundingClientRect().right)")
        assert rights and max(rights) <= width, f"{selector} reaches past {width}px"
    # The play buttons are a comfortable target (WCAG 2.5.8: 24 by 24 px at least).
    size = _play_button(review, 1).bounding_box()
    assert size and size["height"] >= 24 and size["width"] >= 24
