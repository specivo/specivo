"""E2E: client requests, from a client's message to its issue, in the inbox, in the chat and in the settings.

Times are real: a message sent a day ago is overdue, one sent a minute ago is not.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.chat_bot import ALEX, ChatBot, connected
from tests.e2e.e2e_helpers import ConsoleErrorTracker, db_value, role_id
from tests.e2e.pages.chat_page import ChatPage

pytestmark = [pytest.mark.e2e]

ALWAYS = {"timezone": "UTC", "weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "24:00", "holidays": []}
ASKED = "The gate at berth 4 stays shut. Can you look?"
LONG_WORD = "Donaudampfschifffahrtsgesellschaft" * 6


@pytest.fixture
def key(api_client: httpx.Client) -> str:
    project = create_project(api_client, prefix="ACME")
    base = f"/api/v1/projects/{project['key']}/"
    api_client.patch(f"{base}modules/", json={"modules": {"conversations": True}}).raise_for_status()
    api_client.patch(base, json={"working_hours": ALWAYS}).raise_for_status()
    # Staff are the members of the project; an administrator is not one by itself.
    admin = db_value("SELECT id FROM users WHERE login = 'e2e_admin'")
    member = {"user_id": admin, "role_ids": [role_id(api_client, "Manager")]}
    api_client.post(f"{base}members/", json=member).raise_for_status()
    return project["key"]


@pytest.fixture
def chat(api_client: httpx.Client, admin_page: Page, key: str) -> ChatBot:
    """Two threads with a question of a day ago each, and a fresh question outside them."""
    bot = connected(api_client, key, "Harbour rollout")
    admin_page.goto("/")
    bot.links(admin_page, ALEX["external_user_id"])
    now = int((datetime.now(UTC) - bot.start).total_seconds() // 60)
    bot.send(
        bot.says("1", ASKED, minute=10, thread={"external_id": "t1"}),
        bot.says("2", f"Second question {LONG_WORD}", minute=20, thread={"external_id": "t2"}),
        bot.says("3", "And when is the crane free?", minute=now - 1),
    )
    return bot


def _answers(chat: ChatBot, external_id: str, text: str, **fields: object) -> None:
    """Staff writes this moment: what an account wrote before it was linked is not the person's."""
    now = {"occurred_at": datetime.now(UTC).isoformat()}
    chat.send(chat.says(external_id, text, sender=ALEX, **fields) | now)


def _inbox(page: Page, key: str, query: str = "") -> None:
    page.goto(f"/projects/{key}/conversation-requests/{query}")
    expect(page.locator("h1")).to_have_text("Client requests")


def _row(page: Page, words: str) -> Locator:
    return page.get_by_test_id("request-row").filter(has_text=words)


def _count(page: Page, tab: str) -> Locator:
    return page.locator(f'[data-sp-inbox-count="{tab}"]')


def test_an_answer_in_the_chat_takes_the_request_out_of_the_list(admin_page: Page, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    _inbox(admin_page, key)
    expect(admin_page.get_by_test_id("request-row")).to_have_count(3)
    expect(_count(admin_page, "open")).to_have_text("3")
    expect(_count(admin_page, "overdue")).to_have_text("2")
    expect(_row(admin_page, "crane").get_by_test_id("request-overdue")).to_have_count(0)
    admin_page.wait_for_function("window.spRealtime && window.spRealtime.state === 'online'")
    # What a new page or a new row would lose: a mark on another row, and the focus in it.
    other = _row(admin_page, "Second question")
    other.evaluate("row => { row.spKept = true; }")
    other.get_by_test_id("request-assign").focus()
    _answers(chat, "4", "Fixed, please try", thread={"external_id": "t1"})
    expect(_row(admin_page, "berth 4")).to_have_count(0, timeout=15000)
    expect(_count(admin_page, "open")).to_have_text("2")
    expect(_count(admin_page, "resolved")).to_have_text("1")
    assert other.evaluate("row => row.spKept === true")
    expect(other.get_by_test_id("request-assign")).to_be_focused()
    tracker.assert_no_errors()


def test_create_an_issue_from_the_inbox(admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    _inbox(admin_page, key)
    _row(admin_page, "berth 4").get_by_test_id("request-issue").press("Enter")
    dialog = admin_page.get_by_test_id("request-dialog")
    expect(dialog).to_be_visible()
    # The chat is open to its members only: nothing of it is offered unless somebody says so.
    subject = dialog.get_by_test_id("request-issue-subject")
    expect(subject).to_have_value("")
    expect(dialog.get_by_test_id("request-issue-copy-quote")).not_to_be_checked()
    expect(dialog.get_by_test_id("request-issue-copy-hint")).to_contain_text("open to its members only")
    readers = "Everyone who can see the new issue will read the copied words."
    expect(dialog.get_by_test_id("request-issue-copy-quote")).to_have_accessible_description(re.compile(readers))
    copying = dialog.get_by_test_id("request-issue-copy-quote")
    copying.check()
    expect(subject).to_have_value("The gate at berth 4 stays shut.")
    copying.uncheck()
    expect(subject).to_have_value("")
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    _missing_subject(dialog, "request-issue", "sp-request-issue")
    dialog.get_by_test_id("request-issue-subject").fill("Gate stays shut")
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(dialog).to_have_count(0)
    status = admin_page.get_by_test_id("request-status")
    expect(status).to_have_text(re.compile(rf"Issue {key}-\d+ created\."))
    expect(_row(admin_page, "berth 4")).to_have_count(0)
    # The focus goes on to the next request instead of the top of the page.
    expect(admin_page.locator("[data-sp-inbox-list] > li").first).to_be_focused()
    ref = re.search(rf"{key}-\d+", status.inner_text())
    assert ref is not None
    issue = api_client.get(f"/api/v1/issues/{ref.group(0)}/").json()
    assert "berth" not in (issue["description"] or "")
    admin_page.goto(f"/issue/{ref.group(0)}/")
    block = admin_page.get_by_test_id("conversation-quotes-block")
    expect(block).to_contain_text(ASKED)
    expect(block.get_by_test_id("quote-kind")).to_have_text("Chat")
    tracker.assert_no_errors()


def _missing_subject(dialog: Locator, testid: str, field_id: str) -> None:
    """What is wrong is said under the field, for screen readers too, and not again at the end of the dialog."""
    subject, error = dialog.get_by_test_id(f"{testid}-subject"), dialog.get_by_test_id(f"{field_id}-subject-error")
    expect(error).to_have_text("This field is required.")
    expect(error).to_be_visible()
    expect(subject).to_be_focused()
    expect(subject).to_have_attribute("aria-invalid", "true")
    expect(subject).to_have_accessible_description("This field is required.")
    expect(dialog.locator("[data-sp-chat-error]")).to_be_hidden()
    field, line = subject.bounding_box(), error.bounding_box()
    assert field is not None and line is not None and 0 <= line["y"] - field["y"] - field["height"] < 20


def _issue_dialog(page: Page, key: str, where: str) -> tuple[Locator, Locator]:
    """The subject and the copy box of "Create issue" about message 1, from the inbox or from the message's menu."""
    if where == "inbox":
        _inbox(page, key)
        _row(page, "berth 4").get_by_test_id("request-issue").click()
        dialog, name = page.get_by_test_id("request-dialog"), "request-issue"
    else:
        chat = ChatPage(page)
        chat.open(key)
        chat.open_menu(1)
        page.get_by_test_id("menu-issue").click()
        dialog, name = page.get_by_test_id("issue-dialog"), "issue"
    expect(dialog).to_be_visible()
    return dialog.get_by_test_id(f"{name}-subject"), dialog.get_by_test_id(f"{name}-copy-quote")


@pytest.mark.parametrize("where", ["inbox", "message"])
def test_the_subject_holds_words_of_the_chat_only_while_they_are_copied(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str, where: str
) -> None:
    offered = "The gate at berth 4 stays shut."
    subject, copying = _issue_dialog(admin_page, key, where)
    expect(copying).not_to_be_checked()
    expect(subject).to_have_value("")
    copying.check()
    expect(subject).to_have_value(offered)
    copying.uncheck()
    expect(subject).to_have_value("")
    # What somebody typed stays, whatever they do with the box.
    subject.fill("Gate")
    copying.check()
    expect(subject).to_have_value("Gate")
    copying.uncheck()
    expect(subject).to_have_value("Gate")
    # In a chat of the whole project the words are copied from the start.
    _open_to(api_client, key, "project")
    subject, copying = _issue_dialog(admin_page, key, where)
    expect(copying).to_be_checked()
    expect(subject).to_have_value(offered)


def _open_to(api: httpx.Client, key: str, access: str) -> None:
    url = f"/api/v1/projects/{key}/conversations/chat/1/"
    version = api.get(url).json()["lock_version"]
    api.patch(url, json={"access": access, "lock_version": version}).raise_for_status()


def _burst(chat: ChatBot) -> None:
    """Two more messages in the first thread, after the message with number 1: the second is the marker."""
    chat.send(
        chat.says("11", "It worked on Monday", minute=11, thread={"external_id": "t1"}),
        chat.says("12", "The code is 7731", minute=12, thread={"external_id": "t1"}),
    )


def _only_issue(api_client: httpx.Client, key: str) -> dict:
    [found] = api_client.get(f"/api/v1/projects/{key}/issues/").json()["items"]
    return api_client.get(f"/api/v1/issues/{found['key']}/").json()


def test_an_issue_from_a_message_copies_that_message_only(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    _burst(chat)
    subject, copying = _issue_dialog(admin_page, key, "message")
    dialog = admin_page.get_by_test_id("issue-dialog")
    dialog.get_by_test_id("sp-chat-issue-submit").click()
    _missing_subject(dialog, "issue", "sp-chat-issue")
    copying.check()
    subject.fill("Gate stays shut")
    expect(dialog).not_to_contain_text("7731")
    dialog.get_by_test_id("sp-chat-issue-submit").click()
    expect(admin_page.get_by_test_id("chat-message-status")).to_contain_text("created.")
    assert _only_issue(api_client, key)["description"] == f"> {ASKED}"


def test_an_issue_from_a_request_copies_what_the_dialog_shows(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    _burst(chat)
    subject, copying = _issue_dialog(admin_page, key, "inbox")
    dialog = admin_page.get_by_test_id("request-dialog")
    expect(dialog.get_by_test_id("request-quote")).to_contain_text("The code is 7731")
    expect(dialog).to_contain_text("Copy the 3 messages above into the issue")
    copying.check()
    subject.fill("Gate stays shut")
    # The client writes on: that message was not shown, so nothing is made without a look at it.
    chat.send(chat.says("13", "And another secret", minute=13, thread={"external_id": "t1"}))
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(dialog.get_by_test_id("sp-request-dialog-error")).to_contain_text("changed")
    assert api_client.get(f"/api/v1/projects/{key}/issues/").json()["items"] == []
    admin_page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    subject, copying = _issue_dialog(admin_page, key, "inbox")
    expect(dialog).to_contain_text("Copy the 4 messages above into the issue")
    subject.fill("Gate stays shut")
    copying.check()
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(admin_page.get_by_test_id("request-status")).to_contain_text("created.")
    text = _only_issue(api_client, key)["description"]
    assert "The code is 7731" in text and "And another secret" in text


def _edited(chat: ChatBot) -> None:
    chat.send(chat.says("1", "The code is 7731", minute=10, thread={"external_id": "t1"}, version=1))


def _parts(page: Page, where: str) -> tuple[Locator, str, Locator]:
    """The "Create issue" dialog, how the test ids of its parts begin, and the page's line that says what happened."""
    if where == "inbox":
        return page.get_by_test_id("request-dialog"), "sp-request-dialog", page.get_by_test_id("request-status")
    return page.get_by_test_id("issue-dialog"), "sp-chat-issue", page.get_by_test_id("chat-message-status")


@pytest.mark.parametrize("where", ["inbox", "message"])
def test_an_issue_copies_the_words_that_were_read(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str, where: str
) -> None:
    """The client edits the message while the dialog is open: nothing is made until the new words were shown."""
    subject, copying = _issue_dialog(admin_page, key, where)
    copying.check()
    expect(subject).not_to_have_value("")
    _edited(chat)
    dialog, prefix, _line = _parts(admin_page, where)
    submit = dialog.get_by_test_id(f"{prefix}-submit")
    submit.click()
    expect(dialog.get_by_test_id(f"{prefix}-error")).to_contain_text("This is what it says now")
    assert api_client.get(f"/api/v1/projects/{key}/issues/").json()["items"] == []
    expect(dialog.locator(".sp-select-quote")).to_contain_text("The code is 7731")
    # Words nobody chose to copy are not in the subject either.
    expect(copying).not_to_be_checked()
    expect(subject).to_have_value("")
    copying.check()
    expect(subject).to_have_value("The code is 7731")
    submit.click()
    line = "request-status" if where == "inbox" else "chat-message-status"
    expect(admin_page.get_by_test_id(line)).to_contain_text("created.")
    issue = _only_issue(api_client, key)
    assert (issue["subject"], issue["description"]) == ("The code is 7731", "> The code is 7731")


@pytest.mark.parametrize("where", ["inbox", "message"])
def test_words_nobody_wanted_copied_stay_out_after_an_edit(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str, where: str
) -> None:
    """In a chat open to its project the box is ticked from the start; who unticked it is not asked again."""
    _open_to(api_client, key, "project")
    subject, copying = _issue_dialog(admin_page, key, where)
    expect(copying).to_be_checked()
    copying.uncheck()
    subject.fill("Look at berth four")
    _edited(chat)
    dialog, prefix, line = _parts(admin_page, where)
    dialog.get_by_test_id(f"{prefix}-submit").click()
    expect(dialog.get_by_test_id(f"{prefix}-error")).to_contain_text("This is what it says now")
    expect(copying).not_to_be_checked()
    expect(subject).to_have_value("Look at berth four")
    dialog.get_by_test_id(f"{prefix}-submit").click()
    expect(line).to_contain_text("created.")
    issue = _only_issue(api_client, key)
    assert (issue["subject"], issue["description"] or "") == ("Look at berth four", "")


@pytest.mark.parametrize("where", ["inbox", "message"])
def test_a_dialog_closed_while_the_new_words_are_read(admin_page: Page, chat: ChatBot, key: str, where: str) -> None:
    """The page does not say "This is what it says now" when no dialog shows it."""
    subject, _copying = _issue_dialog(admin_page, key, where)
    subject.fill("Look at berth four")
    _edited(chat)
    held: list[Route] = []
    read = "**/dialog/issue/" if where == "inbox" else "**/issue-copying/"
    admin_page.route(read, lambda route: held.append(route))
    dialog, prefix, line = _parts(admin_page, where)
    with admin_page.expect_request(read):
        dialog.get_by_test_id(f"{prefix}-submit").click()
    admin_page.keyboard.press("Escape")
    expect(dialog.locator("form:visible")).to_have_count(0)
    held[0].continue_()
    expect(line).to_have_text("A message was changed since you read it; read it again and try again")


def test_what_was_typed_survives_when_the_new_words_do_not_come(admin_page: Page, chat: ChatBot, key: str) -> None:
    subject, _copying = _issue_dialog(admin_page, key, "message")
    subject.fill("Look at berth four")
    _edited(chat)
    admin_page.route("**/messages/?*", lambda route: route.abort())
    dialog, prefix, _line = _parts(admin_page, "message")
    dialog.get_by_test_id(f"{prefix}-submit").click()
    expect(dialog.get_by_test_id(f"{prefix}-error")).to_contain_text("A message was changed since you read it")
    expect(subject).to_have_value("Look at berth four")
    admin_page.unroute("**/messages/?*")
    dialog.get_by_test_id(f"{prefix}-submit").click()
    expect(dialog.get_by_test_id(f"{prefix}-error")).to_contain_text("This is what it says now")
    expect(subject).to_have_value("Look at berth four")


def test_a_dialog_closed_while_it_sends(admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str) -> None:
    """The issue is that of the dialog as it was sent, and no other dialog opens on top of it."""
    held: list[Route] = []
    admin_page.route("**/passages/1/request/", lambda route: held.append(route))
    subject, _copying = _issue_dialog(admin_page, key, "message")
    subject.fill("Gate stays shut")
    dialog = admin_page.get_by_test_id("issue-dialog")
    dialog.get_by_test_id("sp-chat-issue-submit").click()
    admin_page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page = ChatPage(admin_page)
    page.open_menu(3)
    admin_page.get_by_test_id("menu-issue").click()
    status = admin_page.get_by_test_id("chat-message-status")
    expect(status).to_have_text("The last action is still being sent. Try again in a moment.")
    expect(dialog).to_be_hidden()
    assert len(held) == 1
    held[0].continue_()
    expect(status).to_contain_text("created.")
    issue = _only_issue(api_client, key)
    assert issue["subject"] == "Gate stays shut"
    [link] = api_client.get(f"/api/v1/projects/{key}/conversations/chat/1/links/").json()
    assert (link["target_ref"], link["numbers"]) == (issue["key"], [1])


@pytest.mark.parametrize("where", ["inbox", "message"])
def test_what_went_wrong_is_said_when_the_dialog_is_closed(
    admin_page: Page, chat: ChatBot, key: str, where: str
) -> None:
    held: list[Route] = []
    admin_page.route("**/conversation-requests/*/issue/", lambda route: held.append(route))
    subject, _copying = _issue_dialog(admin_page, key, where)
    subject.fill("Gate stays shut")
    name, line = ("request-dialog", "request-status") if where == "inbox" else ("issue-dialog", "chat-message-status")
    dialog = admin_page.get_by_test_id(name)
    dialog.locator('[type="submit"]').click()
    admin_page.wait_for_timeout(300)
    admin_page.keyboard.press("Escape")
    expect(dialog.locator("form:visible")).to_have_count(0)
    held[0].fulfill(status=500, json={"errors": [{"code": "busy", "message": "The server is busy"}]})
    expect(admin_page.get_by_test_id(line)).to_have_text("The server is busy")


def test_the_choice_to_copy_follows_the_chat(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    """The page is open while an owner restricts the chat: the dialog of a message knows."""
    _open_to(api_client, key, "project")
    subject, copying = _issue_dialog(admin_page, key, "message")
    expect(copying).to_be_checked()
    admin_page.keyboard.press("Escape")
    _open_to(api_client, key, "members")
    ChatPage(admin_page).open_menu(1)
    admin_page.get_by_test_id("menu-issue").click()
    expect(copying).not_to_be_checked()
    expect(subject).to_have_value("")
    expect(admin_page.get_by_test_id("issue-copy-hint")).to_contain_text("open to its members only")


def test_linking_a_request_somebody_dismissed(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    issue = create_issue(api_client, key, "Crane plan")
    _inbox(admin_page, key)
    row = _row(admin_page, "crane")
    row.get_by_test_id("request-link").click()
    dialog = admin_page.get_by_test_id("request-dialog")
    dialog.get_by_test_id("request-target").fill(issue["key"])
    dialog.get_by_test_id("request-target").press("Escape")
    url = f"/api/v1/projects/{key}/conversation-requests/{row.get_attribute('data-sp-request')}/dismiss/"
    api_client.post(url, json={"lock_version": int(row.get_attribute("data-version") or 0)}).raise_for_status()
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(dialog.get_by_test_id("sp-request-dialog-error")).to_contain_text("changed")
    admin_page.keyboard.press("Escape")
    expect(row).to_have_count(0)


def test_the_sidebar_leads_to_ones_own_requests(admin_page: Page, chat: ChatBot, key: str) -> None:
    admin_page.goto("/projects/")
    admin_page.get_by_test_id("sidebar-my-requests").click()
    expect(admin_page).to_have_url(re.compile(r"/my/conversation-requests/$"))
    expect(admin_page.get_by_test_id("sidebar-my-requests")).to_have_attribute("aria-current", "page")


def test_link_assign_dismiss_and_reopen(admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str) -> None:
    issue = create_issue(api_client, key, "Crane plan")
    _inbox(admin_page, key)
    dialog = admin_page.get_by_test_id("request-dialog")

    second = _row(admin_page, "Second question")
    second.get_by_test_id("request-assign").click()
    dialog.get_by_test_id("request-person").fill("a")
    dialog.get_by_role("option").first.click()
    chosen = dialog.get_by_test_id("request-person-chosen").inner_text()
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(second.get_by_test_id("request-assignee")).to_have_text(f"Assigned to {chosen}")
    expect(second.get_by_test_id("request-assign")).to_be_focused()
    admin_page.goto("/my/conversation-requests/")
    expect(admin_page.get_by_test_id("request-row")).to_have_count(1)

    _inbox(admin_page, key)
    second.get_by_test_id("request-dismiss").click()
    dialog.get_by_test_id("request-reason").fill("Only thanks")
    admin_page.keyboard.press("Enter")
    expect(second).to_have_count(0)
    admin_page.get_by_test_id("request-tab-resolved").click()
    expect(second.get_by_test_id("request-outcome")).to_contain_text("Only thanks")
    second.get_by_test_id("request-reopen").click()
    expect(second).to_have_count(0)
    expect(admin_page.get_by_test_id("request-status")).to_have_text("Reopened.")
    expect(_count(admin_page, "open")).to_have_text("3")

    admin_page.get_by_test_id("request-tab-open").click()
    crane = _row(admin_page, "crane")
    crane.get_by_test_id("request-link").click()
    dialog.get_by_test_id("request-target").fill("Crane")
    dialog.get_by_role("option").first.click()
    expect(dialog.get_by_test_id("request-target")).to_have_value(issue["key"])
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(admin_page.get_by_test_id("request-status")).to_have_text(f"Linked to {issue['key']}.")
    expect(crane).to_have_count(0)


def test_enter_links_the_issue_that_was_typed(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    typed, near = create_issue(api_client, key, "Crane plan"), create_issue(api_client, key, "Gate motor")
    # This stack has no embedding model, so the suggestion is put into the real dialog on its way.
    offer = f'<ul><li><button type="button" name="suggested" value="{near["key"]}">{near["key"]}</button></li></ul>'

    def suggest(route: Route) -> None:
        answer = route.fetch()
        head, field, rest = answer.text().partition('<div class="form-group">')
        route.fulfill(response=answer, body=head + offer + field + rest)

    admin_page.route("**/dialog/link/", suggest)
    _inbox(admin_page, key)
    dialog = admin_page.get_by_test_id("request-dialog")
    status = admin_page.get_by_test_id("request-status")
    _row(admin_page, "crane").get_by_test_id("request-link").click()
    target = dialog.get_by_test_id("request-target")
    target.press("Enter")
    expect(dialog.get_by_test_id("sp-request-target-error")).to_have_text("Enter an issue key such as ACME-12.")
    target.fill(typed["key"])
    target.press("Escape")
    target.press("Enter")
    expect(status).to_have_text(f"Linked to {typed['key']}.")
    _row(admin_page, "Second question").get_by_test_id("request-link").click()
    dialog.get_by_role("button", name=near["key"]).click()
    expect(status).to_have_text(f"Linked to {near['key']}.")


def test_saving_an_assignment_nobody_changed_sends_nothing(admin_page: Page, chat: ChatBot, key: str) -> None:
    _inbox(admin_page, key)
    sent: list[str] = []
    admin_page.on("request", lambda request: sent.append(request.method) if request.method == "PATCH" else None)
    button = _row(admin_page, "crane").get_by_test_id("request-assign")
    button.click()
    dialog = admin_page.get_by_test_id("request-dialog")
    person = dialog.get_by_test_id("request-person")
    expect(person).to_have_accessible_description(re.compile("^Nobody chosen"))
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(dialog).to_have_count(0)
    expect(button).to_be_focused()
    assert sent == []


def test_a_dialog_gives_the_focus_back_and_says_what_changed(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    _inbox(admin_page, key)
    row = _row(admin_page, "crane")
    button = row.get_by_test_id("request-dismiss")
    button.click()
    dialog = admin_page.get_by_test_id("request-dialog")
    expect(dialog.get_by_test_id("request-reason")).to_be_focused()
    admin_page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(button).to_be_focused()
    # Somebody else dismisses it while the dialog is open.
    button.click()
    expect(dialog).to_be_visible()
    url = f"/api/v1/projects/{key}/conversation-requests/{row.get_attribute('data-sp-request')}/dismiss/"
    api_client.post(url, json={"lock_version": int(row.get_attribute("data-version") or 0)}).raise_for_status()
    admin_page.wait_for_timeout(1000)
    expect(dialog).to_be_visible()
    dialog.get_by_test_id("sp-request-dialog-submit").click()
    expect(dialog.get_by_test_id("sp-request-dialog-error")).to_be_visible()
    admin_page.keyboard.press("Escape")
    expect(row).to_have_count(0)


def test_the_marks_in_a_chat(admin_page: Page, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    page = ChatPage(admin_page)
    page.open(key)
    marker = page.message(1).get_by_test_id("request-marker")
    expect(marker.get_by_test_id("request-overdue")).to_be_visible()
    expect(page.message(3).get_by_test_id("request-overdue")).to_have_count(0)
    marker.get_by_test_id("request-dismiss").click()
    admin_page.get_by_test_id("request-dialog").get_by_test_id("sp-request-dialog-submit").click()
    expect(marker).to_have_count(0)
    expect(admin_page.get_by_test_id("request-status")).to_have_text("Marked as needing no reply.")
    expect(page.toggle(1)).to_be_focused()
    admin_page.wait_for_function("window.spRealtime && window.spRealtime.state === 'online'")
    _answers(chat, "5", "On Friday")
    expect(page.message(3).get_by_test_id("request-marker")).to_have_count(0, timeout=15000)
    # Any message can be made a request by hand; one of a request that is over cannot.
    page.open(key)
    page.open_menu(4)
    admin_page.get_by_test_id("menu-request").click()
    by_hand = page.message(4).get_by_test_id("request-marker")
    expect(by_hand).to_be_visible()
    # It is over: marking it again is refused, not said to be done.
    by_hand.get_by_test_id("request-dismiss").click()
    admin_page.get_by_test_id("request-dialog").get_by_test_id("sp-request-dialog-submit").click()
    expect(by_hand).to_have_count(0)
    page.open_menu(4)
    admin_page.get_by_test_id("menu-request").click()
    expect(admin_page.get_by_text("belongs to a request that is not open any more")).to_be_visible()
    # The browser itself reports the refusal.
    tracker.errors = [error for error in tracker.errors if "409" not in error]
    tracker.assert_no_errors()


def test_a_long_chat_keeps_all_its_marks(admin_page: Page, chat: ChatBot, key: str) -> None:
    """More waiting requests than the marks one answer holds: reading them anew loses none."""
    more = 205
    chat.send(
        *(chat.says(f"m{n}", f"Question {n}", minute=30 + n, thread={"external_id": f"m{n}"}) for n in range(more))
    )
    page = ChatPage(admin_page)
    page.open(key)
    markers = admin_page.get_by_test_id("request-marker")
    page.scroll.hover()
    for _ in range(60):
        if markers.count() == more + 3:
            break
        admin_page.mouse.wheel(0, -4000)
        admin_page.wait_for_timeout(150)
    expect(markers).to_have_count(more + 3)
    page.message(1).get_by_test_id("request-dismiss").click()
    admin_page.get_by_test_id("request-dialog").get_by_test_id("sp-request-dialog-submit").click()
    expect(admin_page.get_by_test_id("request-status")).to_have_text("Marked as needing no reply.")
    expect(markers).to_have_count(more + 2)
    expect(page.message(2).get_by_test_id("request-marker")).to_be_visible()


def test_the_working_hours_editor(admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str) -> None:
    url = f"/api/v1/projects/{key}/conversation-requests/"

    def due() -> datetime:
        fresh = max(api_client.get(url).json()["items"], key=lambda r: r["first_number"])
        return datetime.fromisoformat(fresh["due_at"])

    before = due()
    admin_page.goto(f"/projects/{key}/settings/")
    admin_page.get_by_test_id("settings-tab-requests").click()
    message = admin_page.get_by_test_id("request-settings-message")
    # What is wrong is said at its field; the first day stands for all of them.
    monday = admin_page.get_by_test_id("working-day-1")
    days = [admin_page.get_by_test_id(f"working-day-{n}") for n in range(1, 8)]
    for day in days:
        day.uncheck()
    admin_page.get_by_test_id("request-settings-save").click()
    expect(admin_page.get_by_test_id("working-days-error")).to_have_text("Choose at least one working day.")
    expect(monday).to_be_focused()
    expect(monday).to_have_accessible_description("Choose at least one working day.")
    for day in days:
        day.check()
    start, end = admin_page.get_by_test_id("working-start"), admin_page.get_by_test_id("working-end")
    start.fill("18:00")
    end.fill("09:00")
    admin_page.get_by_test_id("request-settings-save").click()
    problem = "The working day has to end at least an hour after it starts."
    expect(admin_page.get_by_test_id("working-end-error")).to_have_text(problem)
    expect(admin_page.get_by_test_id("working-days-error")).to_be_hidden()
    expect(end).to_be_focused()
    expect(end).to_have_attribute("aria-invalid", "true")
    start.fill("00:00")
    end.fill("00:00")
    # The message is a minute old: with today, tomorrow and the day after closed it is due later.
    today = datetime.now(UTC).date()
    for ahead in range(3):
        admin_page.get_by_test_id("working-holiday").fill((today + timedelta(days=ahead)).isoformat())
        admin_page.get_by_test_id("working-holiday-add").click()
    expect(admin_page.get_by_test_id("working-holidays").locator("li")).to_have_count(3)
    admin_page.get_by_test_id("request-settings-save").click()
    expect(message).to_contain_text("Saved.")
    assert due() >= before + timedelta(days=2)
    admin_page.reload()
    admin_page.get_by_test_id("settings-tab-requests").click()
    expect(admin_page.get_by_test_id("working-holidays").locator("li")).to_have_count(3)
    expect(end).to_have_value("00:00")


def test_the_reports(admin_page: Page, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{key}/reports/conversation-requests/")
    expect(admin_page.get_by_test_id("report-clients")).to_contain_text("No client")
    past = (datetime.now(UTC).date() - timedelta(days=90)).isoformat()
    admin_page.get_by_test_id("report-from").fill(datetime.now(UTC).date().isoformat())
    admin_page.get_by_test_id("report-to").fill(past)
    admin_page.get_by_role("button", name="Show").click()
    expect(admin_page.get_by_test_id("report-error")).to_be_visible()
    admin_page.get_by_test_id("section-activity").click()
    admin_page.get_by_test_id("activity-days").select_option("90")
    admin_page.get_by_role("button", name="Show").click()
    expect(admin_page).to_have_url(re.compile(r"days=90"))
    expect(admin_page.get_by_test_id("activity-days")).to_have_value("90")
    # The browser itself reports the refused period, which is what this test asked for.
    tracker.errors = [error for error in tracker.errors if "422" not in error]
    tracker.assert_no_errors()


def test_the_report_draws_how_requests_ended(admin_page: Page, api_client: httpx.Client, key: str) -> None:
    clients = []
    for name in ("Harbour Logistics", "Riverside Bakery"):
        body = {"name": f"{name} {key}", "projects": [{"key": key}]}
        made = api_client.post("/api/v1/clients/", json=body)
        made.raise_for_status()
        clients.append(made.json()["id"])
    bot = connected(api_client, key, "Harbour rollout", client_id=clients[0])
    code = api_client.post(f"/api/v1/projects/{key}/conversations/connect-codes/", json={"client_id": clients[1]})
    code.raise_for_status()
    bot.connect(code.json()["code"], "Bakery shop", chat_id="-100777")
    bot.send(bot.says("1", "Thanks a lot", minute=10))
    bot.send(bot.says("1", "Thank you", minute=10), chat_id="-100777")
    url = f"/api/v1/projects/{key}/conversation-requests/"
    for request in api_client.get(url).json()["items"]:
        body = {"lock_version": request["lock_version"]}
        api_client.post(f"{url}{request['id']}/dismiss/", json=body).raise_for_status()
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{key}/reports/conversation-requests/")
    expect(admin_page.get_by_test_id("report-chart")).to_have_attribute("data-sp-drawn", "")
    tracker.assert_no_errors()


@pytest.mark.parametrize(("width", "height"), [(390, 844), (768, 1024), (1280, 800), (1920, 1080)])
def test_no_page_is_wider_than_the_screen(admin_page: Page, chat: ChatBot, key: str, width: int, height: int) -> None:
    admin_page.set_viewport_size({"width": width, "height": height})
    for path in (
        f"/projects/{key}/conversation-requests/",
        f"/projects/{key}/conversations/chat/1/",
        f"/projects/{key}/reports/conversation-requests/",
        f"/projects/{key}/reports/client-activity/",
        "/my/conversation-requests/",
        f"/projects/{key}/settings/",
    ):
        admin_page.goto(path)
        if path.endswith("settings/"):
            admin_page.get_by_test_id("settings-tab-requests").click()
        inside = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        assert admin_page.evaluate(inside), path
    _inbox(admin_page, key)
    admin_page.get_by_test_id("request-issue").first.click()
    expect(admin_page.get_by_test_id("request-dialog")).to_be_visible()
    box = admin_page.get_by_test_id("request-dialog").bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width
