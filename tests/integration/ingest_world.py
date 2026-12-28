"""The chat world with bot services: their accounts, a source and a connected chat, over REST.

``build_ingest_world`` takes ``chat_world.build_chat_world`` and adds the
role "bot" (``ingest_conversations`` only) in the project for three service
accounts:

- ``bot``: works for nobody;
- ``bot_for_author``: works for ``author``, who gets the bot role too;
- ``bot_for_member``: works for ``member``, who may not send messages.

``stranger_bot`` is a service account with the role and no source.

Times are explicit. A test that stores a message calls :func:`prepare`,
whose DDL locks shared tables until the test ends: mark it ``serial``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.integration.chat_world import build_chat_world, chats
from tests.integration.conversation_partition_helpers import ensure_partitions
from tests.integration.meeting_world import World, call, join

SOURCES = "/api/v1/conversation-sources/"
CHAT_ID = "-1002003004"
START = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
BOTS = {"bot": None, "bot_for_author": "author", "bot_for_member": "member", "stranger_bot": None}


async def build_ingest_world(db: AsyncSession, prefix: str) -> World:
    world = await build_chat_world(db, prefix)
    role = Role(name=f"{prefix} Bot", permissions=["ingest_conversations"], builtin=0, issues_visibility="own")
    db.add(role)
    await db.flush()
    for name, person in BOTS.items():
        login = f"{prefix.lower()}_{name}"
        works_for = world.user(person).id if person else None
        user = ServiceAccountFactory.build(login=login, display_name=login, status="active", works_for_id=works_for)
        db.add(user)
        await db.flush()
        await join(db, user, world.project, role)
        _key, raw = await ApiKeyService().create_key(db, user.id, login, check_scope_access=False)
        world.users[name], world.keys[name] = user, raw
    await _also(db, world, "author", role)
    await db.commit()
    clear_role_cache(db)
    return world


async def _also(db: AsyncSession, world: World, who: str, role: Role) -> None:
    """Give *who* another role in the project."""
    from specivo.models.member import Member, MemberRole

    member = await db.scalar(
        select(Member).where(Member.user_id == world.user(who).id, Member.project_id == world.project.id)
    )
    assert member is not None
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def prepare(db: AsyncSession) -> None:
    """What the workers do at start: the partitions a first message needs."""
    await ensure_partitions(db)


async def create_source(client: AsyncClient, world: World, bot: str = "bot", **fields: Any) -> dict:
    """A source whose chats need no recording notice, unless its *settings* say so (test_chat_notice.py)."""
    fields["settings"] = {"require_notice": False, **fields.get("settings", {})}
    body = {"kind": "telegram", "name": "Harbour bot", "service_account_id": world.user(bot).id, **fields}
    resp = await call(client, world, "admin", "POST", SOURCES, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def make_code(client: AsyncClient, world: World, who: str = "author", **fields: Any) -> str:
    resp = await call(client, world, who, "POST", f"{chats(world)}connect-codes/", json=fields)
    assert resp.status_code == 201, resp.text
    return resp.json()["code"]


def chat_url(source: dict, tail: str = "", chat_id: str = CHAT_ID) -> str:
    return f"{SOURCES}{source['id']}/chats/{chat_id}/{tail}"


async def connect(
    client: AsyncClient, world: World, source: dict, bot: str = "bot", chat_id: str = CHAT_ID, **code: Any
) -> dict:
    """Connect a chat with a code of ``author``; the PUT's answer."""
    body = {"title": "Harbour group", "type": "group", "connect_code": await make_code(client, world, **code)}
    resp = await call(client, world, bot, "PUT", chat_url(source, chat_id=chat_id), json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def message(external_id: str, text: str | None = None, *, minute: int = 0, **fields: Any) -> dict:
    """An event sent *minute* minutes after :data:`START` by the client."""
    return {
        "type": "message",
        "external_id": external_id,
        "occurred_at": (START + timedelta(minutes=minute)).isoformat(),
        "sender": {"external_user_id": "501", "display_name": "Dana Wong"},
        "text": text if text is not None else f"Message {external_id}",
        **fields,
    }


async def send(
    client: AsyncClient, world: World, source: dict, *events: Any, bot: str = "bot", **body: Any
) -> Response:
    return await call(client, world, bot, "POST", chat_url(source, "events/"), json={"events": list(events), **body})


async def sent(client: AsyncClient, world: World, source: dict, *events: Any, **kwargs: Any) -> list[dict]:
    """The results of a batch that was accepted."""
    resp = await send(client, world, source, *events, **kwargs)
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


def results(rows: list[dict]) -> list[str]:
    return [row["result"] for row in rows]


async def conversation_of(db: AsyncSession, source: dict, chat_id: str = CHAT_ID) -> Conversation | None:
    return await db.scalar(
        select(Conversation)
        .where(Conversation.source_id == source["id"], Conversation.external_chat_id == chat_id)
        .execution_options(populate_existing=True)
    )


async def stored(db: AsyncSession, source: dict) -> list[Passage]:
    """The passages of the source's chat, in the order they are read."""
    chat = await conversation_of(db, source)
    assert chat is not None
    rows = await db.scalars(
        select(Passage)
        .where(Passage.conversation_id == chat.id)
        .order_by(Passage.occurred_at, Passage.number)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def conversations_in(db: AsyncSession, world: World) -> int:
    ids = [world.project.id, world.other.id]
    stmt = select(func.count()).select_from(Conversation).where(Conversation.project_id.in_(ids))
    return int(await db.scalar(stmt) or 0)
