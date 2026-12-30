"""E2E: chats and clients on the Graph tab of an issue."""

from __future__ import annotations

import os
import re
import subprocess
import textwrap

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker, db_value

pytestmark = [pytest.mark.e2e]

CHAT = "ACME Retail support"


def _write(conversation_id: int, *messages: str) -> None:
    """Store messages in the chat, as an ingest would (no bot runs here)."""
    script = textwrap.dedent(
        f"""
        import asyncio
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from specivo.conversations.models.conversation import Conversation
        from specivo.core.config import get_settings
        from tests.integration.chat_world import add_message

        async def main():
            engine = create_async_engine(get_settings().database_url)
            try:
                async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                    chat = await session.get_one(Conversation, {conversation_id})
                    for text in {messages!r}:
                        await add_message(session, chat, text, speaker="Dana Wong")
            finally:
                await engine.dispose()

        asyncio.run(main())
        """
    )
    command = ["uv", "run", "python", "-c", script]
    result = subprocess.run(command, env={**os.environ}, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.fixture
def discussed(api_client: httpx.Client) -> dict:
    """An issue a client's chat is about: linked to one message, and made from another in the same chat."""
    project = create_project(api_client, prefix="ACME")
    key = project["key"]
    resp = api_client.patch(f"/api/v1/projects/{key}/modules/", json={"modules": {"conversations": True}})
    assert resp.status_code == 200, resp.text
    issue = create_issue(api_client, key, "Retry failed payment exports")
    chat = api_client.post(f"/api/v1/projects/{key}/conversations/", json={"title": CHAT})
    assert chat.status_code == 201, chat.text
    number = int(chat.json()["number"])
    sql = "SELECT id FROM conv.conversations WHERE kind = 'chat' AND number = $1 AND project_id = $2"
    conversation_id = int(str(db_value(sql, number, project["id"])))
    _write(conversation_id, "The export failed again last night.", "Could it retry by itself?")
    client = api_client.post("/api/v1/clients/", json={"name": f"Retail {key}", "projects": [{"key": key}]})
    assert client.status_code == 201, client.text
    db_value(
        "UPDATE conv.conversations SET client_id = (SELECT id FROM clients WHERE key = $1) WHERE id = $2 RETURNING id",
        client.json()["key"],
        conversation_id,
    )
    for message in (1, 2):
        path = f"/api/v1/projects/{key}/conversations/chat/{number}/passages/{message}/links/"
        linked = api_client.post(path, json={"target": issue["key"]})
        assert linked.status_code == 201, linked.text
    other = create_issue(api_client, key, "Rename the export file")
    path = f"/api/v1/projects/{key}/conversations/chat/{number}/passages/2/links/"
    linked = api_client.post(path, json={"target": other["key"]})
    assert linked.status_code == 201, linked.text
    return {"key": key, "issue": issue, "other": other, "client": client.json()}


def test_issue_graph_shows_the_chat_and_its_client(admin_page: Page, discussed: dict) -> None:
    """The chat is a node of its own type and links to its page; its client appears when Clients is ticked."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{discussed['issue']['key']}/")
    admin_page.get_by_test_id("graph-tab").click()
    graph = admin_page.get_by_test_id("issue-graph")
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    items = graph.get_by_test_id("issue-graph-items")
    row = items.locator("li", has_text=CHAT)
    expect(row.locator(".sp-graph-item-type--conversation")).to_have_text("Chat")
    expect(row.locator("a")).to_have_attribute("href", re.compile(r"/conversations/chat/\d+/$"))
    expect(graph.locator(".sp-graph-legend .sp-graph-swatch--conversation")).to_have_count(1)
    # The chat alone, not what else it discussed; its two quotes are one link here, in the list and in the total.
    expect(items).not_to_contain_text(discussed["other"]["key"])
    expect(graph.locator("[data-graph-status]")).to_contain_text("2 items, 1 links")
    links = graph.get_by_test_id("issue-graph-links").locator("li")
    expect(links).to_have_count(1)
    expect(links).to_contain_text("2 quotes")

    graph.locator("label", has_text="Clients").locator("input").check()
    client = items.locator("li", has_text=discussed["client"]["name"])
    expect(client.locator(".sp-graph-item-type--hub")).to_have_text("Client")

    # The client leads to the chat as well, so both go.
    graph.locator("label", has_text="Clients").locator("input").uncheck()
    graph.locator("label", has_text="Meetings and chats").locator("input").uncheck()
    expect(items).not_to_contain_text(CHAT)
    tracker.assert_no_errors()
