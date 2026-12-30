"""Suggestions about the requests of a chat, on top of ``request_world``: agents that propose, people who decide.

``agent_for_author`` is in the chat and works for ``author``; ``call`` with a
person's name uses that person's API key, :func:`signed_in` a browser.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.services.llm_client import OpenAICompatibleClient
from tests.integration.browser_session import browser_headers
from tests.integration.ingest_world import conversation_of
from tests.integration.meeting_world import World, call
from tests.integration.request_world import in_chat

AGENT = "agent_for_author"


async def join_chat(db: AsyncSession, world: World, source: dict, *names: str) -> int:
    """Let *names* open the chat; its id."""
    row = await conversation_of(db, source)
    assert row is not None
    db.add_all(
        ConversationMember(conversation_id=row.id, user_id=world.user(n).id, role="member", origin="person")
        for n in names
    )
    await db.commit()
    return row.id


def item(kind: str, numbers: list[int], quote: str) -> dict:
    return {"kind": kind, "passage_numbers": numbers, "quote": quote}


async def suggestions_url(db: AsyncSession, world: World, source: dict, tail: str = "") -> str:
    return await in_chat(db, world, source, f"request-suggestions/{tail}")


async def propose(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, *items: Any, who: str = AGENT
) -> Response:
    return await call(client, world, who, "POST", await suggestions_url(db, world, source), json={"items": list(items)})


async def outcomes(client: AsyncClient, db: AsyncSession, world: World, source: dict, *items: Any) -> list[str]:
    """``proposed``, or why it was dropped, for each item."""
    resp = await propose(client, db, world, source, *items)
    assert resp.status_code == 200, resp.text
    rows = resp.json()["items"]
    assert [row["index"] for row in rows] == list(range(len(items)))
    return [row["reason"] or row["status"] for row in rows]


async def waiting(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, who: str = "author", query: str = ""
) -> list[dict]:
    resp = await call(client, world, who, "GET", await suggestions_url(db, world, source, query))
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


async def decide(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, suggestion_id: int, action: str, who: str
) -> Response:
    """*action* through the API key of *who*."""
    url = await suggestions_url(db, world, source, f"{suggestion_id}/{action}/")
    return await call(client, world, who, "POST", url)


async def signed_in(client: AsyncClient, world: World, who: str, method: str, url: str, **kwargs: Any) -> Response:
    headers = await browser_headers(client, world.user(who).login)
    return await client.request(method, url, headers=headers, **kwargs)


async def decide_signed_in(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, suggestion_id: int, action: str
) -> Response:
    url = await suggestions_url(db, world, source, f"{suggestion_id}/{action}/")
    return await signed_in(client, world, "author", "POST", url)


async def rows_of(db: AsyncSession) -> list[RequestSuggestion]:
    found = await db.scalars(
        select(RequestSuggestion).order_by(RequestSuggestion.id).execution_options(populate_existing=True)
    )
    return list(found)


@dataclass
class Provider:
    """The project's provider at the other end of the wire: what it was sent, and what it answers."""

    answer: Callable[[str], httpx.Response]
    bodies: list[dict] = field(default_factory=list)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url == "http://models.example.test/v1/chat/completions"
        self.bodies.append(body)
        return self.answer(self.prompt)

    @property
    def prompt(self) -> str:
        """The chat part of the last call."""
        return str(self.bodies[-1]["messages"][1]["content"])

    def client(self) -> OpenAICompatibleClient:
        return OpenAICompatibleClient(
            "http://models.example.test/v1", "small-model", transport=httpx.MockTransport(self._handle)
        )


def completion(text: str, status: int = 200) -> httpx.Response:
    usage = {"prompt_tokens": 120, "completion_tokens": 30}
    return httpx.Response(status, json={"choices": [{"message": {"content": text}}], "usage": usage})


def answers(*items: dict) -> Provider:
    """A provider that suggests *items* (``passage_numbers`` and ``quote``)."""
    return Provider(lambda _prompt: completion(json.dumps({"suggestions": list(items)})))
