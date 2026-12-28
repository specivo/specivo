"""A chat about issues, for who may open it and who may not, on top of the request world.

``author`` owns the chat (and is :data:`~tests.integration.request_world.STAFF` in it),
``participant`` is a member of it, and so is ``agent``, which works for ``member``, who is not.
``member`` and ``manager`` see the project's issues but not the chat. :data:`OUTSIDE` lists the
readers who must learn nothing of it.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.models.client import Client, ClientProject
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.testing.untrusted import split_marked
from tests.integration.ingest_world import conversation_of, sent
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.request_world import build_request_world, client_says, link_to, staff_says, with_staff

TITLE = "Harbour group"
WORDS = "The harbour export fails since Monday."
CLIENT_KEY, CLIENT_NAME = "acme-retail", "ACME Retail"
#: May open the chat. The last one is an agent working for ``author``, which is a member too.
INSIDE = ("author", "participant", "agent_for_author")
#: See the issue, not the chat; ``agent`` is a member of the chat, the person it works for is not.
OUTSIDE = ("member", "manager", "agent")


class Chat:
    """The world, its source, and the chat's id, number and refs."""

    def __init__(self, world: World, source: dict, conversation_id: int, number: int) -> None:
        self.world, self.source = world, source
        self.id, self.number = conversation_id, number
        self.ref = f"chat:{world.project.key}/{number}"

    def issue_ref(self, issue: Issue) -> str:
        return f"{self.world.project.key}-{issue.sequence_number}"


async def build_graph_world(client: AsyncClient, db: AsyncSession, prefix: str, *texts: str) -> Chat:
    """The chat: ``author`` writes :data:`WORDS`, then a client writes *texts*, which make one open request."""
    world = await build_request_world(db, prefix)
    source = await with_staff(client, db, world)
    row = await conversation_of(db, source)
    assert row is not None
    db.add_all(
        ConversationMember(conversation_id=row.id, user_id=world.user(name).id, role="member", origin="person")
        for name in ("participant", "agent", "agent_for_author")
    )
    await db.commit()
    asked = (client_says(f"m{i}", i, text=text) for i, text in enumerate(texts, start=2))
    await sent(client, world, source, staff_says("m1", 1, text=WORDS), *asked)
    return Chat(world, source, row.id, row.number)


async def discussed(client: AsyncClient, db: AsyncSession, chat: Chat, name: str = "Export", number: int = 1) -> Issue:
    """An issue linked to message *number* of the chat."""
    issue = await add_issue(db, chat.world, name)
    resp = await link_to(client, db, chat.world, chat.source, number, chat.issue_ref(issue))
    assert resp.status_code == 201, resp.text
    return issue


async def with_client(db: AsyncSession, chat: Chat, *, dedicated: bool = False) -> Client:
    """The client the chat is held with, in the world's project."""
    row = Client(key=CLIENT_KEY, name=CLIENT_NAME, home_project_id=chat.world.project.id)
    db.add(row)
    await db.flush()
    db.add(ClientProject(client_id=row.id, project_id=chat.world.project.id, dedicated=dedicated))
    conversation = await conversation_of(db, chat.source)
    assert conversation is not None
    conversation.client_id = row.id
    await db.commit()
    return row


async def people_on(db: AsyncSession, project: Project, *values: str) -> None:
    project.settings = {**(project.settings or {}), "graph_people_edges": list(values)}
    await db.commit()


async def links(client: AsyncClient, chat: Chat, who: str | None, ref: str, **params: Any) -> Response:
    return await call(client, chat.world, who, "GET", "/api/v1/links/", params={"ref": ref, **params})


async def graph(client: AsyncClient, chat: Chat, who: str | None, ref: str, **params: Any) -> dict:
    resp = await links(client, chat, who, ref, **params)
    assert resp.status_code == 200, (who, resp.text)
    return resp.json()


def edges(read: dict, *kinds: str) -> list[dict]:
    return [edge for edge in read["edges"] if edge["kind"] in kinds]


def assert_silent(text: str, chat: Chat, who: str) -> None:
    """Nothing of the chat is in an answer: not its title, words, ref, writers or edge kinds."""
    for secret in (TITLE, WORDS, chat.ref, "Conversations:", "requested_in", "with_client", "wrote_in", "chat:"):
        assert secret not in text, (who, secret, text)


def marked(text: str) -> Any:
    return split_marked(text)
