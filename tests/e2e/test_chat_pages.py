"""E2E: connecting a chat, reading it, saying who somebody is, hiding text, and the keyboard and small screens."""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.chat_bot import ALEX, ChatBot, connected
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.chat_page import ChatList, ChatPage

pytestmark = [pytest.mark.e2e]

SECRET = "The gate code is 7731."
LONG_WORD = "Donaudampfschifffahrtsgesellschaft" * 6


@pytest.fixture
def key(api_client: httpx.Client) -> str:
    project = create_project(api_client, prefix="ACME")
    resp = api_client.patch(f"/api/v1/projects/{project['key']}/modules/", json={"modules": {"conversations": True}})
    assert resp.status_code == 200, resp.text
    return project["key"]


@pytest.fixture
def chat(api_client: httpx.Client, key: str) -> ChatBot:
    """A chat with 130 messages; the last ones are a question, an answer and a long name with a long word."""
    bot = connected(api_client, key, "Harbour rollout")
    lines = [bot.says(str(n), f"Update number {n}", minute=n) for n in range(1, 127)]
    long = {"external_user_id": "502", "display_name": "Wilhelmina " + "Featherstonehaugh" * 4}
    bot.send(
        *lines,
        bot.says("127", SECRET, minute=130),
        bot.says("128", "Thank you", minute=131, sender=ALEX, reply_to_external_id="127"),
        bot.says("129", LONG_WORD, minute=132, sender=long),
        bot.says("130", "<script>document.title='owned'</script>", minute=133),
    )
    return bot


def test_connect_a_chat(admin_page: Page, api_client: httpx.Client, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    bot = ChatBot(api_client, key)
    chats = ChatList(admin_page)
    chats.open(key)
    expect(admin_page.get_by_test_id("chats-empty")).to_be_visible()
    chats.connect.first.click()
    expect(chats.dialog).to_be_visible()
    chats.dialog.get_by_test_id("connect-submit").click()
    command = chats.dialog.get_by_test_id("connect-command")
    expect(command).to_have_text(re.compile(r"^/connect \S+$"))
    bot.connect(command.inner_text().removeprefix("/connect "), "Harbour rollout")
    done = chats.dialog.get_by_test_id("connect-done")
    expect(done).to_contain_text("Harbour rollout", timeout=15000)
    chats.dialog.get_by_test_id("connect-open").click()
    expect(admin_page).to_have_url(re.compile(r"/conversations/chat/1/$"))
    expect(admin_page.get_by_test_id("chat-empty")).to_be_visible()
    tracker.assert_no_errors()


def test_closing_the_dialog_returns_the_focus(admin_page: Page, chat: ChatBot, key: str) -> None:
    chats = ChatList(admin_page)
    chats.open(key)
    chats.connect.first.click()
    expect(chats.dialog).to_be_visible()
    admin_page.keyboard.press("Escape")
    expect(chats.dialog).to_be_hidden()
    expect(chats.connect.first).to_be_focused()


def test_read_and_scroll_to_older_messages(admin_page: Page, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    page = ChatPage(admin_page)
    page.open(key)
    expect(page.message(130)).to_be_in_viewport()
    expect(page.message(130).get_by_test_id("message-text")).to_have_text("<script>document.title='owned'</script>")
    expect(admin_page).not_to_have_title("owned")
    expect(page.messages).to_have_count(50)
    page.scroll.hover()
    for _ in range(40):
        if page.messages.count() == 130:
            break
        admin_page.mouse.wheel(0, -4000)
        admin_page.wait_for_timeout(150)
    expect(page.messages).to_have_count(130)
    numbers = page.messages.evaluate_all("items => items.map(i => Number(i.dataset.message))")
    assert numbers == list(range(1, 131))
    page.message(128).get_by_test_id("message-reply").click()
    expect(page.message(127)).to_be_in_viewport()
    tracker.assert_no_errors()


def test_older_messages_by_keyboard_go_on_beside_the_link(admin_page: Page, chat: ChatBot, key: str) -> None:
    page = ChatPage(admin_page)
    page.open(key)
    link = admin_page.get_by_test_id("messages-older")
    link.focus()
    admin_page.wait_for_timeout(400)
    expect(page.messages).to_have_count(50)
    expect(link).to_be_focused()
    admin_page.keyboard.press("Enter")
    expect(page.messages).to_have_count(100)
    expect(page.message(81)).to_be_focused()
    expect(admin_page.get_by_test_id("chat-message-status")).to_have_text("Older messages loaded.")


def test_older_messages_without_javascript(browser, e2e_server: str, _admin_auth, chat: ChatBot, key: str) -> None:
    context = browser.new_context(
        base_url=e2e_server, java_script_enabled=False, viewport={"width": 1280, "height": 800}
    )
    context.add_cookies(_admin_auth[1])
    page = ChatPage(context.new_page())
    page.open(key)
    expect(page.message(130)).to_be_in_viewport()
    page.page.get_by_test_id("messages-older").click()
    expect(page.message(80)).to_be_attached()
    expect(page.message(130)).to_have_count(0)
    context.close()


def test_the_menu_by_keyboard(admin_page: Page, chat: ChatBot, key: str) -> None:
    page = ChatPage(admin_page)
    page.open(key, query="?at=127#p127")
    page.toggle(127).focus()
    admin_page.keyboard.press("Enter")
    expect(page.menu).to_be_visible()
    expect(admin_page.get_by_test_id("menu-copy")).to_be_focused()
    admin_page.keyboard.press("ArrowDown")
    expect(admin_page.get_by_test_id("menu-history")).to_be_focused()
    admin_page.keyboard.press("Escape")
    expect(page.menu).to_be_hidden()
    expect(page.toggle(127)).to_be_focused()
    admin_page.keyboard.press("Enter")
    admin_page.keyboard.press("End")
    expect(admin_page.get_by_test_id("menu-delete")).to_be_focused()
    admin_page.keyboard.press("Enter")
    expect(admin_page.get_by_test_id("delete-dialog")).to_be_visible()
    admin_page.keyboard.press("Escape")
    expect(admin_page.get_by_test_id("delete-dialog")).to_be_hidden()
    expect(page.toggle(127)).to_be_focused()


def test_the_issue_field_says_nothing_before_it_was_asked(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    """No "No matches" before anything was typed; Escape closes the field's list first, then the dialog."""
    issue = create_issue(api_client, key, "Spring sale banner")
    page = ChatPage(admin_page)
    page.open(key)
    page.open_menu(130)
    admin_page.get_by_test_id("menu-link").click()
    dialog = admin_page.get_by_test_id("link-dialog")
    field, menu = dialog.get_by_test_id("link-target"), dialog.locator(".sp-ac-menu")
    expect(field).to_be_focused()
    admin_page.wait_for_timeout(500)  # an answer that must not come
    expect(menu).to_be_hidden()
    expect(field).to_have_attribute("aria-expanded", "false")
    field.press_sequentially("zebra")
    expect(menu.get_by_text("No matches")).to_be_visible()
    field.fill("Spring sale")
    expect(menu.get_by_role("option", name=issue["key"])).to_be_visible()
    field.press("Escape")
    expect(menu).to_be_hidden()
    expect(dialog).to_be_visible()
    expect(field).to_have_value("Spring sale")
    # Before the answer came, Escape drops the list that is on its way, not what was typed.
    field.press_sequentially("s")
    field.press("Escape")
    expect(dialog).to_be_visible()
    expect(field).to_have_value("Spring sales")
    admin_page.wait_for_timeout(500)
    expect(menu).to_be_hidden()
    field.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.toggle(130)).to_be_focused()


def test_a_message_from_a_file_says_so_in_a_dialog_too(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    chat.brings(api_client, key, "The old gate code")
    page = ChatPage(admin_page)
    page.open(key)
    expect(page.messages.first).to_be_visible()
    for number, marked in ((131, True), (130, False)):
        page.toggle(number).scroll_into_view_if_needed()
        for action in ("link", "redact"):
            page.open_menu(number)
            admin_page.get_by_test_id(f"menu-{action}").click()
            dialog = admin_page.get_by_test_id(f"{action}-dialog")
            note = admin_page.get_by_test_id(f"sp-chat-{action}-from-file")
            expect(dialog).to_be_visible()
            expect(note).to_be_visible() if marked else expect(note).to_be_hidden()
            admin_page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()


def test_a_late_answer_to_earlier_text_is_not_shown(
    admin_page: Page, api_client: httpx.Client, chat: ChatBot, key: str
) -> None:
    """The answer to "zebra" comes just after the text was changed: it says nothing about the new text."""
    issue = create_issue(api_client, key, "Spring sale banner")
    page = ChatPage(admin_page)
    page.open(key)
    held: list[Route] = []
    admin_page.route("**/issues/autocomplete/**q=zebra*", lambda route: held.append(route))
    page.open_menu(130)
    admin_page.get_by_test_id("menu-link").click()
    dialog = admin_page.get_by_test_id("link-dialog")
    field, menu = dialog.get_by_test_id("link-target"), dialog.locator(".sp-ac-menu")
    field.fill("zebra")
    expect(menu.get_by_text("Searching")).to_be_visible()
    # Every text the list shows from here on; the earlier answer is let go in the pause before the next question.
    menu.evaluate(
        """el => { window.spSeen = [];
        const note = () => { if (el.checkVisibility()) window.spSeen.push(el.innerText); };
        new MutationObserver(note).observe(el, {attributes: true, childList: true, subtree: true}); }"""
    )
    field.fill("Spring sale")
    for route in held:
        route.fulfill(json=[])
    expect(menu.get_by_role("option", name=issue["key"])).to_be_visible()
    seen = admin_page.evaluate("window.spSeen")
    assert held and seen and not any("No matches" in text for text in seen), seen


def test_hide_words_of_a_message(admin_page: Page, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    page = ChatPage(admin_page)
    page.open(key)
    page.open_menu(127)
    admin_page.get_by_test_id("menu-redact").click()
    words = admin_page.get_by_test_id("redact-text")
    expect(words).to_have_value(SECRET)
    words.evaluate("el => { el.focus(); el.setSelectionRange(17, 21); }")
    expect(admin_page.get_by_test_id("redact-part")).to_be_checked()
    admin_page.get_by_test_id("sp-chat-redact-submit").click()
    expect(page.message(127).get_by_test_id("message-text")).to_have_text("The gate code is [redacted].")
    expect(page.scroll).not_to_contain_text("7731")
    expect(page.toggle(127)).to_be_focused()
    page.open_menu(127)
    admin_page.get_by_test_id("menu-history").click()
    expect(admin_page.get_by_test_id("chat-history")).to_contain_text("7731")  # an administrator signed in
    tracker.assert_no_errors()


def test_saying_who_somebody_is_renames_the_turns(admin_page: Page, chat: ChatBot, key: str) -> None:
    page = ChatPage(admin_page)
    page.open(key)
    row = admin_page.get_by_test_id("person-row").filter(has_text="Alex Rivera")
    target = row.locator("input[role='combobox'], input[type='text']").first
    target.click()
    target.press_sequentially("Alexandra Rivera", delay=20)
    admin_page.get_by_role("option", name="Alexandra Rivera").last.click()
    expect(page.message(128).get_by_test_id("message-speaker")).to_have_text("Alexandra Rivera")
    renamed = admin_page.get_by_test_id("person-row").filter(has_text="Alexandra Rivera")
    expect(renamed.get_by_test_id("person-saved")).to_be_visible()
    expect(renamed).to_be_focused()
    expect(renamed.locator(".sp-ac-menu")).to_be_hidden()


def test_no_page_is_wider_than_the_screen(responsive_page: Page, viewport_size: dict, chat: ChatBot, key: str) -> None:
    tracker = ConsoleErrorTracker().attach(responsive_page)
    page = ChatPage(responsive_page)
    chats = ChatList(responsive_page)
    for tab in (None, "", "?tab=people", "?tab=members", "?tab=history", "?tab=settings", "?q=Update", "?at=129"):
        if tab is None:
            chats.open(key)
        else:
            page.open(key, query=tab)
        wide = responsive_page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert wide <= 0, (tab, viewport_size, wide)
    inner = page.scroll.evaluate("el => el.scrollWidth - el.clientWidth")
    assert inner <= 0, inner
    page.open_menu(129)
    for button in page.menu.locator("button, a").all():
        box = button.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= viewport_size["width"]
    tracker.assert_no_errors()


def test_link_a_chat_account_on_the_profile(admin_page: Page, chat: ChatBot) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto("/my/profile/")
    admin_page.get_by_test_id("chat-account-link").click()
    command = admin_page.get_by_test_id("chat-account-command")
    expect(command).to_have_text(re.compile(r"^/link \S+$"))
    tracker.assert_no_errors()
