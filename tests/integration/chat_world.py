"""A project with chats and every kind of reader, on top of the meetings world.

``build_chat_world`` takes ``meeting_world.build_world`` (its people, keys,
projects and roles) and

- switches the conversations module on in both projects;
- gives Viewer ``view_conversations``, Editor also
  ``manage_conversations`` and Deleter also ``delete_conversations``.
  ``manager`` holds ``*``, ``issues_only`` no conversations permission;
- adds ``other_member``: an Editor of the other project only.

Two service accounts work for a person: ``agent`` for ``member``,
``agent_for_author`` for ``author``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, Thread
from specivo.conversations.models.passage import Passage, Speaker, normalize_label
from specivo.conversations.services.conversation_service import take_numbers
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.testing.factories.meeting import PassageFactory
from tests.factories.user import UserFactory
from tests.integration.conversation_partition_helpers import ensure_partitions
from tests.integration.meeting_world import World, build_world, call, join

TITLE = "Harbour rollout with the client"
WORDS = "The gate code is 7731 for the night crew."
SENT = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)

_EXTRA = {
    "Viewer": ["view_conversations"],
    "Editor": ["view_conversations", "manage_conversations"],
    "Deleter": ["view_conversations", "manage_conversations", "delete_conversations"],
}


async def build_chat_world(db: AsyncSession, prefix: str) -> World:
    world = await build_world(db, prefix)
    db.add_all([EnabledModule(project_id=p.id, name="conversations") for p in (world.project, world.other)])
    for name, permissions in _EXTRA.items():
        role = await db.scalar(select(Role).where(Role.name == f"{prefix} {name}"))
        assert role is not None
        role.permissions = [*role.permissions, *permissions]
        if name == "Editor":
            editor = role
    login = f"{prefix.lower()}_other_member"
    user = UserFactory.build(login=login, display_name=f"{prefix} other member", status="active")
    db.add(user)
    await db.flush()
    await join(db, user, world.other, editor)
    _key, raw = await ApiKeyService().create_key(db, user.id, login)
    world.users["other_member"], world.keys["other_member"] = user, raw
    await db.commit()
    clear_role_cache(db)
    return world


def chats(world: World) -> str:
    return f"/api/v1/projects/{world.project.key}/conversations/"


def chat(world: World, number: int, tail: str = "") -> str:
    return f"{chats(world)}chat/{number}/{tail}"


async def create_chat(client: AsyncClient, world: World, who: str = "author", **fields: object) -> dict:
    """A chat by *who* over REST; *members* are logins of the world."""
    names = fields.pop("members", ())
    members = [{"user_id": world.user(name).id} for name in names]  # type: ignore[attr-defined]
    body = {"title": TITLE, "members": members, **fields}
    resp = await call(client, world, who, "POST", chats(world), json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def chat_row(db: AsyncSession, world: World, number: int) -> Conversation:
    row = await db.scalar(
        select(Conversation)
        .where(Conversation.project_id == world.project.id, Conversation.kind == "chat", Conversation.number == number)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def add_message(
    db: AsyncSession,
    conversation: Conversation,
    text: str = WORDS,
    *,
    at: datetime = SENT,
    speaker: str | None = "Dana (client)",
    thread: Thread | None = None,
) -> Passage:
    """One message as an ingest will store it: the next number, no position, the time it was sent."""
    # As the workers do at start (task ensure_conversation_partitions). The DDL locks the shared
    # passage tables until the test ends, so a test that stores a message is marked ``serial``.
    await ensure_partitions(db)
    speaker_id = None
    if speaker is not None:
        found = await db.scalar(
            select(Speaker).where(Speaker.conversation_id == conversation.id, Speaker.label == speaker)
        )
        if found is None:
            found = Speaker(conversation_id=conversation.id, label=speaker, label_normalized=normalize_label(speaker))
            db.add(found)
            await db.flush()
        speaker_id = found.id
    passage = PassageFactory.build(
        kind=conversation.kind,
        conversation_id=conversation.id,
        project_id=conversation.project_id,
        number=await take_numbers(db, conversation, 1),
        position=None,
        occurred_at=at,
        text_origin="typed",
        speaker_id=speaker_id,
        thread_id=thread.id if thread is not None else None,
        text=text,
    )
    db.add(passage)
    await db.commit()
    return passage


def codes(responses: list[Response]) -> list[int]:
    return [r.status_code for r in responses]
