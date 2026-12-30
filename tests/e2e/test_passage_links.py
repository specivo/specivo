"""E2E: selecting passages on the meeting page, the toolbar's actions, the markers, and the Conversations block.

A held meeting with 20 passages five seconds apart and a 90-second silent
recording (no media offset). Passage 12 starts at 0:55. Passage 15 holds
Thai text, an astral character, "&" and "<": a sentence of it is selected by
dragging over its words, and its offsets must be code points of the stored
text. The admin (UTC) works through the page; the API checks what was stored.
No AI provider is configured: nothing may offer a "Suggested" section.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.test_meetings import silence_wav

pytestmark = [pytest.mark.e2e]

MIXED = "ขอบคุณครับ 👍 all. The Thai build ships on Friday & keeps <tags> as text. Next topic."
SENTENCE = "The Thai build ships on Friday & keeps <tags> as text."


def _lines() -> str:
    lines = []
    for n in range(20):
        speaker = ("Alex Kim", "Nok Sriwan")[(n // 2) % 2]
        text = MIXED if n == 14 else f"Point {n + 1} of the export review."
        lines.append(f"[00:{n * 5 // 60:02d}:{n * 5 % 60:02d}] {speaker}: {text}")
    return "\n".join(lines)


def _meeting(api: httpx.Client, project: str, **fields: object) -> int:
    base = f"/api/v1/projects/{project}/meetings/"
    resp = api.post(
        base,
        json={
            "title": "Export review",
            "starts_at": "2026-12-03T10:00:00",
            "timezone": "Asia/Bangkok",
            "status": "held",
            **fields,
        },
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    imported = api.post(f"{base}{number}/transcript/", json={"content": _lines(), "filename": "review.txt"})
    assert imported.status_code == 201, imported.text
    media = api.post(f"{base}{number}/media/", files={"file": ("review.wav", silence_wav(90), "audio/wav")})
    assert media.status_code == 201, media.text
    return number


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "PSL")["key"]


@pytest.fixture
def meeting(api_client: httpx.Client, project: str) -> int:
    return _meeting(api_client, project)


def _open(page: Page, project: str, number: int, suffix: str = "") -> None:
    page.goto(f"/projects/{project}/meetings/{number}/{suffix}")
    expect(page.get_by_test_id("transcript-passage").first).to_be_visible()
    page.wait_for_function("() => window.spTranscriptSelect !== undefined")


def _passage(page: Page, number: int):
    return page.locator(f"#p{number}")


def _links(api: httpx.Client, project: str, number: int) -> list[dict]:
    resp = api.get(f"/api/v1/projects/{project}/meetings/{number}/passage-links/")
    assert resp.status_code == 200, resp.text
    return list(resp.json()["items"])


def _link_from_dialog(page: Page, target: str) -> None:
    dialog = page.get_by_test_id("link-dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_test_id("link-target").fill(target)
    dialog.get_by_test_id("sp-select-link-submit").click()
    expect(dialog).to_be_hidden()


def _issue_block(page: Page, ref: str):
    page.goto(f"/issue/{ref}/")
    block = page.get_by_test_id("conversation-quotes-block")
    expect(block).to_be_visible()
    return block


def test_link_a_passage_then_play_it_from_the_issue(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    issue = create_issue(api_client, project, "Ship the export")
    _open(admin_page, project, meeting)
    expect(admin_page.get_by_text("Suggested")).to_have_count(0)

    _passage(admin_page, 12).get_by_test_id("transcript-text").click()
    bar = admin_page.get_by_test_id("selection-toolbar")
    expect(bar).to_be_visible()
    expect(admin_page.get_by_test_id("selection-summary")).to_have_text(re.compile(r"Passage 12 selected"))
    expect(_passage(admin_page, 12)).to_have_class(re.compile(r"\bsp-transcript-selected\b"))
    admin_page.get_by_test_id("selection-link").click()
    expect(admin_page.get_by_test_id("link-dialog").get_by_test_id("selection-quote")).to_have_text(
        "Point 12 of the export review."
    )
    _link_from_dialog(admin_page, issue["key"])
    expect(bar).to_be_hidden()
    expect(admin_page.get_by_test_id("review-message")).to_contain_text(f"Linked to {issue['key']}")
    marker = _passage(admin_page, 12).get_by_test_id("passage-marker")
    expect(marker).to_be_visible()
    expect(_passage(admin_page, 12)).to_have_class(re.compile(r"\bsp-transcript-cited\b"))
    [stored] = _links(api_client, project, meeting)
    assert [(p["from"], p["to"], p["start_offset"], p["end_offset"]) for p in stored["parts"]] == [
        (12, None, None, None)
    ], stored

    block = _issue_block(admin_page, issue["key"])
    quote = block.get_by_test_id("conversation-quote")
    expect(quote).to_have_count(1)
    expect(quote.get_by_test_id("quote-speaker")).to_have_text("Nok Sriwan")
    expect(quote.get_by_test_id("quote-text")).to_have_text("Point 12 of the export review.")
    play = quote.get_by_test_id("quote-play")
    expect(play).to_contain_text("0:55")

    play.click()
    expect(admin_page).to_have_url(re.compile(rf"/meetings/{meeting}/#p12$"))
    expect(_passage(admin_page, 12)).to_have_class(re.compile(r"\bsp-transcript-current\b"))
    admin_page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').currentTime >= 55")
    state = admin_page.evaluate(
        "() => { const p = document.querySelector('[data-sp-transcript-player]');"
        " return {time: p.currentTime, paused: p.paused,"
        " status: document.querySelector('[data-sp-transcript-status]')?.textContent || ''}; }"
    )
    assert 55 <= state["time"] < 62, state
    # Started, or (a browser that refuses to start by itself) at the passage and saying so.
    assert not state["paused"] or "Press Play" in state["status"], state
    tracker.assert_no_errors()


def test_a_sentence_inside_a_passage_is_stored_as_a_code_point_span(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    issue = create_issue(api_client, project, "Keep tags as text")
    _open(admin_page, project, meeting)
    text = _passage(admin_page, 15).get_by_test_id("transcript-text")
    expect(text).to_have_text(MIXED)
    # Drag over the sentence's words: the selection the browser makes, then the mouseup it ends with.
    text.evaluate(
        """(el, sentence) => {
            const node = el.firstChild;
            const at = node.data.indexOf(sentence);
            const range = document.createRange();
            range.setStart(node, at);
            range.setEnd(node, at + sentence.length);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, button: 0}));
        }""",
        SENTENCE,
    )
    expect(admin_page.get_by_test_id("selection-summary")).to_have_text(re.compile(r"Passage 15 selected"))
    admin_page.get_by_test_id("selection-link").click()
    expect(admin_page.get_by_test_id("link-dialog").get_by_test_id("selection-quote")).to_have_text(SENTENCE)
    _link_from_dialog(admin_page, issue["key"])

    [stored] = _links(api_client, project, meeting)
    part = stored["parts"][0]
    start = MIXED.index(SENTENCE)  # Python counts code points: the astral thumbs-up is one.
    assert (part["from"], part["start_offset"], part["end_offset"]) == (15, start, start + len(SENTENCE)), part

    block = _issue_block(admin_page, issue["key"])
    expect(block.get_by_test_id("quote-text")).to_have_text(SENTENCE)
    expect(block).not_to_contain_text("ขอบคุณครับ")
    expect(block).not_to_contain_text("Next topic")


def test_ranges_of_one_meeting_make_one_action_item_and_its_issue(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    _open(admin_page, project, meeting)
    _passage(admin_page, 3).get_by_test_id("transcript-text").click()
    _passage(admin_page, 5).get_by_test_id("transcript-text").click(modifiers=["Shift"])
    _passage(admin_page, 9).get_by_test_id("transcript-text").click(modifiers=["ControlOrMeta"])
    expect(admin_page.get_by_test_id("selection-summary")).to_have_text(re.compile(r"3.5, 9"))
    for n, selected in ((2, False), (3, True), (4, True), (5, True), (6, False), (9, True)):
        cls = re.compile(r"\bsp-transcript-selected\b")
        if selected:
            expect(_passage(admin_page, n)).to_have_class(cls)
        else:
            expect(_passage(admin_page, n)).not_to_have_class(cls)

    admin_page.get_by_test_id("selection-action").click()
    dialog = admin_page.get_by_test_id("action-dialog")
    expect(dialog.get_by_test_id("selection-quote")).to_contain_text("…")
    dialog.get_by_test_id("action-text").fill("Send the export sample")
    dialog.get_by_test_id("sp-select-action-submit").click()
    expect(dialog).to_be_hidden()
    expect(_passage(admin_page, 3).get_by_test_id("passage-marker")).to_be_visible()
    expect(_passage(admin_page, 9).get_by_test_id("passage-marker")).to_be_visible()
    expect(_passage(admin_page, 4)).to_have_class(re.compile(r"\bsp-transcript-cited\b"))

    found = api_client.get(f"/api/v1/projects/{project}/meetings/{meeting}/action-items/").json()
    items = found["items"] if isinstance(found, dict) else found
    assert [p["from"] for p in items[0]["parts"]] == [3, 9], items

    admin_page.goto(f"/projects/{project}/meetings/{meeting}/?tab=summary")
    item = admin_page.get_by_test_id("meeting-action-item").filter(has_text="Send the export sample")
    item.get_by_test_id("action-item-create-issue").click()
    issue_dialog = admin_page.get_by_test_id("item-issue-dialog")
    expect(issue_dialog.get_by_test_id("item-issue-subject")).to_have_value("Send the export sample")
    issue_dialog.get_by_test_id("item-issue-submit").click()
    expect(issue_dialog).to_be_hidden()
    expect(item.get_by_test_id("action-item-issue")).to_have_text(re.compile(rf"^{project}-\d+$"))
    tracker.assert_no_errors()


def test_keyboard_only_decision_and_issue_from_a_restricted_meeting(
    admin_page: Page, api_client: httpx.Client, project: str
) -> None:
    number = _meeting(api_client, project, title="Partner terms", visibility="participants")
    _open(admin_page, project, number)

    # The passage's menu button, as Tab reaches it; Enter opens the menu, Enter selects the passage.
    _passage(admin_page, 6).get_by_test_id("passage-menu").focus()
    admin_page.keyboard.press("Enter")
    expect(admin_page.get_by_test_id("passage-menu-items")).to_be_visible()
    expect(admin_page.get_by_test_id("passage-menu-select")).to_be_focused()
    admin_page.keyboard.press("Enter")
    expect(admin_page.get_by_test_id("passage-menu-items")).to_be_hidden()
    admin_page.keyboard.press("Shift+ArrowDown")
    admin_page.keyboard.press("Shift+ArrowDown")
    expect(admin_page.get_by_test_id("selection-summary")).to_have_text(re.compile(r"6.8"))

    admin_page.keyboard.press("d")
    dialog = admin_page.get_by_test_id("decision-dialog")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_test_id("decision-title")).to_be_focused()
    admin_page.keyboard.press("ControlOrMeta+a")
    admin_page.keyboard.type("Hosted export first")
    dialog.get_by_test_id("decision-statement").focus()
    admin_page.keyboard.press("Enter")  # a new line in the statement, not a submit
    expect(dialog).to_be_visible()
    dialog.get_by_test_id("sp-select-decision-submit").focus()
    admin_page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()
    expect(admin_page.get_by_test_id("review-message")).to_contain_text("Decision recorded")
    expect(_passage(admin_page, 6).get_by_test_id("passage-marker")).to_be_visible()

    # Esc clears; I on a focused passage creates an issue from it, the quote unticked for a restricted meeting.
    _passage(admin_page, 10).get_by_test_id("passage-menu").focus()
    admin_page.keyboard.press("i")
    issue_dialog = admin_page.get_by_test_id("issue-dialog")
    expect(issue_dialog).to_be_visible()
    expect(issue_dialog.get_by_test_id("issue-copy-quote")).not_to_be_checked()
    expect(issue_dialog.get_by_test_id("issue-copy-note")).to_contain_text("participants only")
    issue_dialog.get_by_test_id("issue-subject").fill("Review the partner terms")
    issue_dialog.get_by_test_id("sp-select-issue-submit").focus()
    admin_page.keyboard.press("Enter")
    expect(issue_dialog).to_be_hidden()
    message = admin_page.get_by_test_id("review-message")
    expect(message).to_contain_text(re.compile(rf"Issue {project}-\d+ created"))
    ref = re.search(rf"{project}-\d+", message.inner_text())
    assert ref is not None
    created = api_client.get(f"/api/v1/issues/{ref.group(0)}/").json()
    assert "Point 10 of the export review." not in (created.get("description") or ""), created

    # The marker's panel: Escape closes it and gives the focus back to the marker.
    marker = _passage(admin_page, 10).get_by_test_id("passage-marker")
    marker.focus()
    admin_page.keyboard.press("Enter")
    expect(_passage(admin_page, 10).get_by_test_id("passage-citations")).to_be_visible()
    admin_page.keyboard.press("Escape")
    expect(_passage(admin_page, 10).get_by_test_id("passage-citations")).to_be_hidden()
    expect(marker).to_be_focused()


def test_the_subject_holds_words_of_the_meeting_only_while_they_are_copied(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    words = "Point 10 of the export review."

    def dialog_of(number: int) -> tuple[Locator, Locator]:
        _open(admin_page, project, number)
        _passage(admin_page, 10).get_by_test_id("passage-menu").focus()
        admin_page.keyboard.press("i")
        dialog = admin_page.get_by_test_id("issue-dialog")
        expect(dialog.get_by_test_id("selection-quote")).to_have_text(words)
        return dialog.get_by_test_id("issue-subject"), dialog.get_by_test_id("issue-copy-quote")

    # A project's own meeting: the words are copied from the start.
    subject, copying = dialog_of(meeting)
    expect(copying).to_be_checked()
    readers = "Everyone who can see the new issue will read the copied words."
    expect(copying).to_have_accessible_description(re.compile(readers))
    expect(subject).to_have_value(words)
    copying.uncheck()
    expect(subject).to_have_value("")

    # A restricted one: only when somebody asks for it.
    subject, copying = dialog_of(_meeting(api_client, project, title="Partner terms", visibility="participants"))
    expect(copying).not_to_be_checked()
    expect(subject).to_have_value("")
    copying.check()
    expect(subject).to_have_value(words)
    copying.uncheck()
    expect(subject).to_have_value("")
    # What somebody typed stays, whatever they do with the box.
    subject.fill("Review the partner terms")
    copying.check()
    copying.uncheck()
    expect(subject).to_have_value("Review the partner terms")
    admin_page.get_by_test_id("sp-select-issue-submit").click()
    expect(admin_page.get_by_test_id("review-message")).to_contain_text("created")
    ref = re.search(rf"{project}-\d+", admin_page.get_by_test_id("review-message").inner_text())
    assert ref is not None
    issue = api_client.get(f"/api/v1/issues/{ref.group(0)}/").json()
    assert issue["subject"] == "Review the partner terms"
    assert "Point 10" not in (issue["description"] or ""), issue


def test_remove_a_link_from_its_marker(admin_page: Page, api_client: httpx.Client, project: str, meeting: int) -> None:
    issue = create_issue(api_client, project, "Drop this link")
    base = f"/api/v1/projects/{project}/meetings/{meeting}/"
    linked = api_client.post(base + "passage-links/", json={"target": issue["key"], "parts": [{"from": 4, "to": 5}]})
    assert linked.status_code == 201, linked.text
    _open(admin_page, project, meeting)
    expect(_passage(admin_page, 5)).to_have_class(re.compile(r"\bsp-transcript-cited\b"))
    _passage(admin_page, 4).get_by_test_id("passage-marker").click()
    pop = _passage(admin_page, 4).get_by_test_id("passage-citations")
    expect(pop.get_by_test_id("citation-link")).to_contain_text(issue["key"])
    pop.get_by_test_id("citation-remove").click()
    expect(_passage(admin_page, 4).get_by_test_id("passage-marker")).to_have_count(0)
    expect(_passage(admin_page, 5)).not_to_have_class(re.compile(r"\bsp-transcript-cited\b"))
    assert _links(api_client, project, meeting) == []


def test_a_range_in_search_results_takes_only_the_matches(admin_page: Page, project: str, meeting: int) -> None:
    admin_page.goto(f"/projects/{project}/meetings/{meeting}/?q=Point+1")
    expect(_passage(admin_page, 10)).to_be_visible()
    expect(_passage(admin_page, 5)).to_have_count(0)
    _passage(admin_page, 1).get_by_test_id("transcript-text").click()
    _passage(admin_page, 10).get_by_test_id("transcript-text").click(modifiers=["Shift"])
    # Passages 2 to 9 are not on the page: Shift+click adds the match as its own range instead of 1 to 10.
    expect(admin_page.get_by_test_id("selection-summary")).to_have_text(re.compile(r"\b1, 10\b"))
