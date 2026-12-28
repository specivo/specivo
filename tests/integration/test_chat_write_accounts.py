"""Account changes between authentication and the write's lock."""

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.services import chat_accounts, ingest_access
from specivo.models.user import User
from specivo.services.conversation_ports import CoreProjectAccess
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_world import chats
from tests.integration.ingest_world import (
    SOURCES,
    build_ingest_world,
    chat_url,
    connect,
    create_source,
    make_code,
    send,
)
from tests.integration.meeting_world import World, call

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_ingest_world(db_session, "CWA")


async def _changed_while_waiting(session: AsyncSession, user_id: int, **changes: str | bool) -> None:
    # Let the locked read see the change while the already authenticated ORM actor stays stale.
    await session.execute(
        update(User).where(User.id == user_id).values(**changes).execution_options(synchronize_session=False)
    )


@pytest.mark.parametrize("tail", ["", "connect-codes/"], ids=["chat", "connect-code"])
@pytest.mark.parametrize(
    ("account_status", "by_key", "status_code"),
    [("locked", False, 404), ("deactivated", True, 404), ("locked", True, 201)],
    ids=["locked-browser", "deactivated-key", "locked-key"],
)
async def test_project_chat_creation_rechecks_the_writer(
    client: AsyncClient,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    tail: str,
    account_status: str,
    by_key: bool,
    status_code: int,
) -> None:
    actor = world.user("author")
    lock_project = CoreProjectAccess.lock_project

    async def lock_then_change(core, session, project_id):
        locked = await lock_project(core, session, project_id)
        await _changed_while_waiting(session, actor.id, status=account_status)
        return locked

    monkeypatch.setattr(CoreProjectAccess, "lock_project", lock_then_change)
    headers = (
        {"Authorization": f"Bearer {world.keys['author']}"} if by_key else await browser_headers(client, actor.login)
    )
    data = {} if tail else {"title": "Planning chat"}
    response = await client.post(f"{chats(world)}{tail}", headers=headers, json=data)
    assert response.status_code == status_code, response.text


@pytest.mark.parametrize("method", ["PUT", "DELETE"], ids=["set", "remove"])
async def test_source_account_link_rechecks_the_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    source = await create_source(client, world)
    owner = world.user("author")
    admin = world.user("admin")
    url = f"{SOURCES}{source['id']}/links/123/"
    headers = await browser_headers(client, admin.login)
    linked = await client.put(url, headers=headers, json={"user_id": owner.id})
    assert linked.status_code == 200, linked.text
    lock_source = chat_accounts._lock_source

    async def lock_then_demote(session, source_id):
        locked = await lock_source(session, source_id)
        await _changed_while_waiting(session, admin.id, is_admin=False)
        return locked

    monkeypatch.setattr(chat_accounts, "_lock_source", lock_then_demote)
    response = await client.request(
        method,
        url,
        headers=headers,
        json={"user_id": world.user("member").id},
    )
    assert response.status_code == 403, response.text
    identity = await db_session.get_one(ChatIdentity, (source["id"], "123"), populate_existing=True)
    assert identity.user_id == owner.id


@pytest.mark.parametrize(("account_status", "status_code"), [("deactivated", 404), ("locked", 200)])
async def test_ingest_rechecks_the_bot(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, account_status: str, status_code: int
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    lock_chat = ingest_access._lock_soon

    async def lock_then_change(session, chat):
        locked = await lock_chat(session, chat)
        await _changed_while_waiting(session, world.user("bot").id, status=account_status)
        return locked

    monkeypatch.setattr(ingest_access, "_lock_soon", lock_then_change)
    response = await send(client, world, source)
    assert response.status_code == status_code, response.text


async def test_connecting_a_chat_rechecks_the_bot(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await create_source(client, world)
    body = {"title": "Planning chat", "type": "group", "connect_code": await make_code(client, world)}
    lock_project = CoreProjectAccess.lock_project

    async def lock_then_deactivate(core, session, project_id):
        locked = await lock_project(core, session, project_id)
        await _changed_while_waiting(session, world.user("bot").id, status="deactivated")
        return locked

    monkeypatch.setattr(CoreProjectAccess, "lock_project", lock_then_deactivate)
    response = await call(client, world, "bot", "PUT", chat_url(source), json=body)
    assert response.status_code == 404, response.text
