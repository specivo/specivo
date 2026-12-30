"""Account changes between authentication and the write's lock."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.erasure import ErasureBlock, ErasureConversation, ErasureRequest
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.source import Source
from specivo.conversations.services import chat_accounts, erasure, ingest_access
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import conversation_erasure
from specivo.services.conversation_ports import CoreProjectAccess
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import link_code, use_code
from tests.integration.chat_world import chats
from tests.integration.erasure_world import account, confirm, preview
from tests.integration.ingest_world import (
    SOURCES,
    build_ingest_world,
    chat_url,
    connect,
    conversation_of,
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


async def test_erasure_confirmation_rechecks_the_administrator(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    now = datetime.now(UTC)
    db_session.add_all(
        [
            ChatIdentity(source_id=source["id"], external_user_id="123", first_seen_at=now, last_seen_at=now),
            Speaker(conversation_id=chat.id, label="Client", label_normalized="client", external_user_id="123"),
        ]
    )
    await db_session.commit()
    body = await preview(client, world, accounts=[account(source, "123")], block=True)
    admin_id = world.user("admin").id
    lock_chats = erasure.lock_many

    async def lock_then_demote(session, chat_ids):
        locked = await lock_chats(session, chat_ids)
        assert [row.id for row in locked] == [chat.id]
        await _changed_while_waiting(session, admin_id, is_admin=False)
        return locked

    monkeypatch.setattr(erasure, "lock_many", lock_then_demote)
    pending = Mock()
    monkeypatch.setattr(conversation_erasure, "_pending", pending)
    response = await confirm(client, world, body["id"])
    assert response.status_code == 403, response.text

    request = await db_session.get_one(ErasureRequest, body["id"], populate_existing=True)
    assert request.status == "preview" and request.confirmed_at is None
    assert await db_session.scalar(select(ErasureBlock).where(ErasureBlock.request_id == request.id)) is None
    assert (
        await db_session.scalar(select(ErasureConversation).where(ErasureConversation.request_id == request.id)) is None
    )
    pending.append.assert_not_called()
    event = await db_session.scalar(
        select(SecurityAuditLog).where(
            SecurityAuditLog.user_id == admin_id,
            SecurityAuditLog.resource_id == request.id,
            SecurityAuditLog.event_type == "access_denied",
            SecurityAuditLog.resource_type == "erasure_request",
        )
    )
    assert event is not None


async def test_recording_preference_rechecks_the_administrator_before_lifting_a_block(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await create_source(client, world)
    request = ErasureRequest(subject={"accounts": [], "external_participants": []}, status="done")
    db_session.add(request)
    await db_session.flush()
    key = chat_accounts.erasure_blocks.account_key(source["id"], "123")
    db_session.add(ErasureBlock(key_hash=key, request_id=request.id, kept=True))
    await db_session.commit()
    admin = world.user("admin")
    lock_source = chat_accounts._lock_source

    async def lock_then_demote(session, source_id):
        locked = await lock_source(session, source_id)
        await _changed_while_waiting(session, admin.id, is_admin=False)
        return locked

    monkeypatch.setattr(chat_accounts, "_lock_source", lock_then_demote)
    headers = await browser_headers(client, admin.login)
    response = await client.put(
        f"{SOURCES}{source['id']}/identities/123/preferences/",
        headers=headers,
        json={"do_not_record": False},
    )
    assert response.status_code == 403, response.text
    assert await db_session.get(ErasureBlock, (key, request.id), populate_existing=True) is not None
    assert await db_session.get(ChatIdentity, (source["id"], "123")) is None


@pytest.mark.parametrize("operation", ["link", "preference"])
async def test_source_account_bot_write_rechecks_the_account(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    source = await create_source(client, world)
    code = await link_code(client, world, "member") if operation == "link" else None
    bot_id = world.user("bot").id
    open_source = ingest_access.open_source

    async def open_then_deactivate(session, source_id, actor, **kwargs):
        locked = await open_source(session, source_id, actor, **kwargs)
        if kwargs.get("lock_for") == "connect":
            await _changed_while_waiting(session, bot_id, status="deactivated")
        return locked

    monkeypatch.setattr(ingest_access, "open_source", open_then_deactivate)
    if code is not None:
        response = await use_code(client, world, source, "123", code)
    else:
        response = await call(
            client,
            world,
            "bot",
            "POST",
            f"{SOURCES}{source['id']}/identities/123/preferences/",
            json={"do_not_record": True},
        )
    assert response.status_code == 404, response.text
    assert await db_session.get(ChatIdentity, (source["id"], "123")) is None
    if code is not None:
        monkeypatch.setattr(ingest_access, "open_source", open_source)
        retry = await use_code(client, world, source, "123", code)
        assert retry.status_code == 200, retry.text


async def test_source_update_rechecks_the_administrator(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await create_source(client, world)
    admin_id = world.user("admin").id
    scalar = AsyncSession.scalar

    async def lock_then_demote(session, statement, *args, **kwargs):
        result = await scalar(session, statement, *args, **kwargs)
        if isinstance(result, Source) and statement._for_update_arg is not None:
            await _changed_while_waiting(session, admin_id, is_admin=False)
        return result

    monkeypatch.setattr(AsyncSession, "scalar", lock_then_demote)
    response = await call(
        client,
        world,
        "admin",
        "PATCH",
        f"{SOURCES}{source['id']}/",
        json={"name": "Changed source", "lock_version": source["lock_version"]},
    )
    assert response.status_code == 403, response.text
    row = await db_session.get_one(Source, source["id"], populate_existing=True)
    assert row.name == source["name"] and row.lock_version == source["lock_version"]


@pytest.mark.parametrize("change", [{"is_admin": False}, {"status": "deactivated"}], ids=["demoted", "deactivated"])
async def test_source_update_rechecks_the_person_of_an_agent(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, str | bool],
) -> None:
    source = await create_source(client, world)
    person = world.user("author")
    person.is_admin = world.user("bot_for_author").is_admin = True
    await db_session.commit()
    person_id = person.id
    path, version = f"{SOURCES}{source['id']}/", source["lock_version"]
    allowed = await call(
        client, world, "bot_for_author", "PATCH", path, json={"name": "By the agent", "lock_version": version}
    )
    assert allowed.status_code == 200, allowed.text
    scalar = AsyncSession.scalar

    async def lock_then_change(session, statement, *args, **kwargs):
        result = await scalar(session, statement, *args, **kwargs)
        if isinstance(result, Source) and statement._for_update_arg is not None:
            await _changed_while_waiting(session, person_id, **change)
        return result

    monkeypatch.setattr(AsyncSession, "scalar", lock_then_change)
    body = {"name": "Changed source", "lock_version": allowed.json()["lock_version"]}
    response = await call(client, world, "bot_for_author", "PATCH", path, json=body)
    assert response.status_code == 403, response.text
    row = await db_session.get_one(Source, source["id"], populate_existing=True)
    assert row.name == "By the agent"


async def test_create_chat_refusal_names_creation(
    client: AsyncClient,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_id = world.user("admin").id
    lock_project = CoreProjectAccess.lock_project

    async def lock_then_demote(core, session, project_id):
        locked = await lock_project(core, session, project_id)
        await _changed_while_waiting(session, admin_id, is_admin=False)
        return locked

    monkeypatch.setattr(CoreProjectAccess, "lock_project", lock_then_demote)
    response = await call(client, world, "admin", "POST", chats(world), json={"title": "Planning chat"})
    assert response.status_code == 403, response.text
    assert response.json()["errors"][0]["message"] == "You no longer have permission to create a conversation"
