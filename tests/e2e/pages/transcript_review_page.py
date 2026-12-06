"""Page Object Model for transcript review on the meeting page (/projects/KEY/meetings/N/).

The player bar (``player-*``), the review toggle (``review-toggle``), each
passage's tools (``review-edit``, ``review-merge``, ``review-delete``, behind
``review-menu`` at tablet and mobile width), the editor (``review-editor``
with ``review-text``, ``review-speaker``, ``review-save``, ``review-split``),
the message line (``review-message``), the header's verification
(``meeting-transcript``, ``meeting-verified-by``, ``meeting-verify``,
``meeting-unverify``) and the History tab's rows (``history-row``).
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class TranscriptReview:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.header = page.get_by_test_id("meeting-header")
        self.player = page.locator("[data-sp-transcript-player]")
        self.bar = page.get_by_test_id("player-bar")
        self.play = page.get_by_test_id("player-play")
        self.back = page.get_by_test_id("player-back")
        self.speed = page.get_by_test_id("player-speed")
        self.time = page.get_by_test_id("player-time")
        self.toggle = page.get_by_test_id("review-toggle")
        self.keys_toggle = page.get_by_test_id("review-keys-toggle")
        self.keys = page.get_by_test_id("review-keys")
        self.passages = page.get_by_test_id("transcript-passage")
        self.editor = page.get_by_test_id("review-editor")
        self.text = page.get_by_test_id("review-text")
        self.speaker = page.get_by_test_id("review-speaker")
        self.new_label = page.get_by_test_id("review-new-label")
        self.save = page.get_by_test_id("review-save")
        self.split = page.get_by_test_id("review-split")
        self.conflict = page.get_by_test_id("review-conflict")
        self.message = page.get_by_test_id("review-message")
        self.badge = page.get_by_test_id("meeting-transcript")
        self.verified_by = page.get_by_test_id("meeting-verified-by")
        self.verify = page.get_by_test_id("meeting-verify")
        self.unverify = page.get_by_test_id("meeting-unverify")
        self.history_rows = page.get_by_test_id("history-row")

    def open(self, key: str, number: int, suffix: str = "") -> None:
        self.page.goto(f"/projects/{key}/meetings/{number}/{suffix}")
        expect(self.header).to_be_visible()
        self.page.wait_for_function("() => window.spTranscriptReview !== undefined")

    def passage(self, number: int) -> Locator:
        return self.page.locator(f"#p{number}")

    def text_of(self, number: int) -> Locator:
        return self.passage(number).get_by_test_id("transcript-text")

    def texts(self) -> list[str]:
        return [t.strip() for t in self.page.get_by_test_id("transcript-text").all_inner_texts()]

    def start_review(self) -> None:
        self.toggle.click()
        expect(self.toggle).to_have_attribute("aria-pressed", "true")

    def tool(self, number: int, name: str) -> Locator:
        """A passage's tool; at tablet and mobile width its menu is opened first."""
        passage = self.passage(number)
        menu = passage.get_by_test_id("review-menu")
        if menu.is_visible():
            menu.click()
        return passage.get_by_test_id(f"review-{name}")

    def edit(self, number: int) -> None:
        self.tool(number, "edit").click()
        expect(self.passage(number).get_by_test_id("review-editor")).to_be_visible()

    def play_at(self, seconds: float) -> None:
        """Move the recording to *seconds* and tell the page, as playback would (no waiting in real time)."""
        self.player.evaluate("(el, s) => { el.currentTime = s; el.dispatchEvent(new Event('timeupdate')); }", seconds)

    def current(self) -> Locator:
        return self.page.locator(".sp-transcript-passage[aria-current='true']")

    def history_actions(self) -> list[str]:
        return [row.get_attribute("data-action") or "" for row in self.history_rows.all()]
