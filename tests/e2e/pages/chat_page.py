"""Page Object Model for the pages of chats (/projects/KEY/conversations/...).

The list (``chat-row``), the "Connect a chat" dialog, and one chat: its
messages (list items ``id="p<number>"`` in the region ``#sp-chat-scroll``),
the one menu that opens under a message, its dialogs, and the People tab.
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class ChatList:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.connect = page.get_by_test_id("chat-connect")
        self.rows = page.get_by_test_id("chat-row")
        self.dialog = page.get_by_test_id("connect-dialog")

    def open(self, key: str, query: str = "") -> None:
        self.page.goto(f"/projects/{key}/conversations/{query}")
        expect(self.page.locator("h1")).to_contain_text("Chats")


class ChatPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.messages = page.get_by_test_id("chat-message")
        self.scroll = page.locator("#sp-chat-scroll")
        self.menu = page.get_by_test_id("message-menu-items")

    def open(self, key: str, number: int = 1, query: str = "") -> None:
        self.page.goto(f"/projects/{key}/conversations/chat/{number}/{query}")
        expect(self.page.get_by_test_id("chat-header")).to_be_visible()

    def message(self, number: int) -> Locator:
        return self.page.locator(f"#p{number}")

    def toggle(self, number: int) -> Locator:
        return self.message(number).get_by_test_id("message-menu")

    def open_menu(self, number: int) -> None:
        self.toggle(number).click()
        expect(self.menu).to_be_visible()

    def tab(self, name: str) -> None:
        self.page.get_by_test_id(f"chat-tab-{name}").click()
        expect(self.page.get_by_test_id(f"chat-panel-{name}")).to_be_visible()
