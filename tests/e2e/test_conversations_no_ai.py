"""E2E: a chat from the first message to an erasure in the browser, on the guarded server with no AI.

The server is the one of ``test_knowledge_no_ai.py``: any call to the embedding service or to a chat client writes a
marker file and fails, for as long as the server runs. What the pages do not do (search, the edits of a source) is
walked at every level in ``tests/integration/test_conversations_journeys.py``.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from playwright.sync_api import BrowserContext, expect

from specivo.testing.e2e_base import browser_session_client, create_project
from tests.e2e.chat_bot import ALEX, connected
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.chat_page import ChatList, ChatPage
from tests.e2e.test_knowledge_no_ai import (  # noqa: F401
    ai_calls,
    guarded_context,
    no_ai_server,
    no_default_model,
)

pytestmark = pytest.mark.e2e

ASKED = "Could you open the gate? The code is 7731."


def test_a_chat_is_worked_with_no_ai(request: pytest.FixtureRequest) -> None:
    context: BrowserContext = request.getfixturevalue("guarded_context")
    # The recording notice and the bot's key take a browser session, not a login token.
    server: str = request.getfixturevalue("no_ai_server")
    api: httpx.Client = browser_session_client(server, context.cookies())
    marker: Path = request.getfixturevalue("ai_calls")
    key = create_project(api, prefix="CNA")["key"]
    on = api.patch(f"/api/v1/projects/{key}/modules/", json={"modules": {"conversations": True}})
    assert on.status_code == 200, on.text
    bot = connected(api, key, "Harbour rollout")
    bot.send(bot.says("1", ASKED), bot.says("2", "One moment", minute=2, sender=ALEX))

    browser = context.new_page()
    tracker = ConsoleErrorTracker().attach(browser)
    chats = ChatList(browser)
    chats.open(key)
    expect(chats.rows).to_have_count(1)
    page = ChatPage(browser)
    page.open(key)
    expect(page.message(1).get_by_test_id("message-text")).to_have_text(ASKED)

    # An issue made of the message, with its words.
    page.open_menu(1)
    browser.get_by_test_id("menu-issue").click()
    dialog = browser.get_by_test_id("issue-dialog")
    dialog.get_by_test_id("issue-subject").fill("Open the gate")
    browser.get_by_test_id("sp-chat-issue-submit").click()
    expect(dialog).to_be_hidden()
    made = api.get(f"/api/v1/projects/{key}/issues/").json()["items"]
    assert [issue["subject"] for issue in made] == ["Open the gate"]

    # A few of its words hidden.
    page.open(key)
    page.open_menu(1)
    browser.get_by_test_id("menu-redact").click()
    words = browser.get_by_test_id("redact-text")
    expect(words).to_have_value(ASKED)
    at = ASKED.index("7731")
    words.evaluate(f"el => {{ el.focus(); el.setSelectionRange({at}, {at + 4}); }}")
    browser.get_by_test_id("sp-chat-redact-submit").click()
    expect(page.message(1).get_by_test_id("message-text")).to_have_text(
        "Could you open the gate? The code is [redacted]."
    )

    # The source edits its other message and deletes it.
    bot.send(bot.says("2", "On my way", minute=2, sender=ALEX, version=2))
    page.open(key)
    expect(page.message(2).get_by_test_id("message-text")).to_have_text("On my way")
    bot.send({"type": "delete", "external_id": "2"})
    page.open(key)
    expect(page.scroll).not_to_contain_text("On my way")

    assert not marker.exists(), marker.read_text()
    tracker.assert_no_errors()
    browser.close()
    api.close()
