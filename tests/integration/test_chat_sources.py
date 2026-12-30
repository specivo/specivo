"""Sources, connect codes, chat facts and cursors over REST: who may do what, and what is stored."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.source import ConnectCode, Source
from specivo.conversations.services.one_time_codes import hash_code
from specivo.models.client import Client, ClientProject
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_world import chat, chats
from tests.integration.ingest_world import (
    CHAT_ID,
    SOURCES,
    build_ingest_world,
    chat_url,
    connect,
    conversation_of,
    conversations_in,
    create_source,
    make_code,
    message,
    send,
)
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CIS")


def _code(resp: object) -> str:
    return resp.json()["errors"][0]["code"]  # type: ignore[attr-defined]


async def _events(db: AsyncSession, event: str) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


async def test_only_administrators_manage_sources(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    body = {"kind": "slack", "name": "Mine", "service_account_id": world.user("bot").id}
    for who in ("manager", "author", "bot", "outsider"):
        answers = [
            await call(client, world, who, "GET", SOURCES),
            await call(client, world, who, "POST", SOURCES, json=body),
            await call(client, world, who, "GET", f"{SOURCES}{source['id']}/"),
            await call(client, world, who, "PATCH", f"{SOURCES}{source['id']}/", json={"lock_version": 0}),
        ]
        assert [r.status_code for r in answers] == [403] * 4, who
        assert not any("Harbour bot" in r.text for r in answers)
    listed = (await call(client, world, "admin", "GET", SOURCES)).json()
    assert source["id"] in [item["id"] for item in listed["items"]]


async def test_a_source_is_created_changed_and_paused_with_audit(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world, settings={"require_notice": True, "default_access": "project"})
    assert source["settings"] == {"require_notice": True, "on_source_delete": "purge", "default_access": "project"}
    assert source["service_account_id"] == world.user("bot").id

    url = f"{SOURCES}{source['id']}/"
    changed = await call(
        client,
        world,
        "admin",
        "PATCH",
        url,
        json={"lock_version": source["lock_version"], "settings": {"on_source_delete": "hide"}},
    )
    assert changed.json()["settings"] == {
        "require_notice": True,
        "on_source_delete": "hide",
        "default_access": "project",
    }
    stale = await call(
        client, world, "admin", "PATCH", url, json={"lock_version": source["lock_version"], "status": "paused"}
    )
    assert (stale.status_code, _code(stale)) == (409, "conflict_lock_version")
    version = changed.json()["lock_version"]
    paused = await call(client, world, "admin", "PATCH", url, json={"lock_version": version, "status": "paused"})
    assert paused.json()["status"] == "paused"

    for event in ("created", "updated", "paused"):
        rows = [r for r in await _events(db_session, f"conversation_source_{event}") if r.resource_id == source["id"]]
        assert len(rows) == 1, event
        assert "Harbour" not in str(rows[0].details)
        assert rows[0].details["service_account_id"] == world.user("bot").id


async def test_a_source_needs_an_active_service_account(client: AsyncClient, world: World) -> None:
    for user_id in (world.user("author").id, 2_147_483_600):
        body = {"kind": "telegram", "name": "Bot", "service_account_id": user_id}
        resp = await call(client, world, "admin", "POST", SOURCES, json=body)
        assert (resp.status_code, resp.json()["errors"][0]["field"]) == (422, "service_account_id")


async def test_deleting_the_account_leaves_a_source_nobody_can_send_for(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world, "stranger_bot")
    account = await db_session.get(User, world.user("stranger_bot").id)
    await db_session.delete(account)
    await db_session.commit()
    row = await db_session.scalar(
        select(Source).where(Source.id == source["id"]).execution_options(populate_existing=True)
    )
    assert row is not None
    assert row.service_account_id is None


# ---------------------------------------------------------------------------
# Connecting
# ---------------------------------------------------------------------------


async def test_a_chat_without_a_code_is_not_connected_and_nothing_is_stored(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    before = await conversations_in(db_session, world)
    for resp in (
        await call(client, world, "bot", "PUT", chat_url(source), json={"title": "Secret group"}),
        await send(client, world, source, message("1")),
        await call(client, world, "bot", "GET", chat_url(source, "cursor/")),
        await call(client, world, "bot", "PUT", chat_url(source, "cursor/"), json={"expected": {}, "cursor": {}}),
    ):
        assert (resp.status_code, _code(resp)) == (404, "chat_not_connected")
    assert await conversations_in(db_session, world) == before


async def _client(db: AsyncSession, world: World) -> Client:
    """A client of the project."""
    made = Client(name="Harbour Lines", key="harbour-lines")
    db.add(made)
    await db.flush()
    db.add(ClientProject(client_id=made.id, project_id=world.project.id))
    await db.commit()
    return made


async def test_a_code_takes_only_a_client_the_project_still_has(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    harbour = await _client(db_session, world)
    unknown = await call(
        client, world, "author", "POST", f"{chats(world)}connect-codes/", json={"client_id": harbour.id + 1}
    )
    assert (unknown.status_code, unknown.json()["errors"][0]["field"]) == (422, "client_id")
    assert await db_session.scalar(select(ConnectCode.id)) is None

    code = await make_code(client, world, client_id=harbour.id)
    harbour.archived_at = datetime.now(UTC)
    await db_session.commit()
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={"title": "x", "connect_code": code})
    assert resp.status_code == 201, resp.text
    made = await conversation_of(db_session, source)
    assert made is not None and made.client_id is None


async def test_a_code_connects_a_chat_in_its_project_once(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    harbour = await _client(db_session, world)
    code = await make_code(client, world, access="project", client_id=harbour.id)

    body = {"title": "Harbour\u202e group", "type": "supergroup", "can_read_all": False, "member_count": 12}
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={**body, "connect_code": code})
    assert resp.status_code == 201, resp.text
    shown = resp.json()
    assert (shown["title"], shown["status"], shown["can_read_all"]) == ("Harbour group", "active", False)
    assert shown["settings"] == {"require_notice": False, "on_source_delete": "purge"}
    assert shown["notice"] == {"state": "none", "language": None, "version": None, "posted_at": None}

    made = await conversation_of(db_session, source)
    assert made is not None
    assert shown["ref"] == f"chat:{world.project.key}/{made.number}"
    assert (made.project_id, made.access, made.client_id) == (world.project.id, "project", harbour.id)
    assert made.author_id == world.user("author").id
    members = (
        await db_session.execute(
            select(ConversationMember.user_id, ConversationMember.role).where(
                ConversationMember.conversation_id == made.id
            )
        )
    ).all()
    assert [tuple(m) for m in members] == [(world.user("author").id, "owner")]

    # The same code for another chat, and the same chat again.
    again = await call(
        client, world, "bot", "PUT", chat_url(source, chat_id="-9"), json={"title": "x", "connect_code": code}
    )
    assert (again.status_code, _code(again)) == (422, "connect_code_invalid")
    assert await conversation_of(db_session, source, "-9") is None
    same = await call(client, world, "bot", "PUT", chat_url(source), json={"title": "Harbour group"})
    assert (same.status_code, same.json()["ref"]) == (200, shown["ref"])

    (connected,) = [r for r in await _events(db_session, "conversation_connected") if r.resource_id == made.id]
    assert connected.details["connected_by"] == world.user("author").id
    assert connected.details["autonomous"] is True
    assert "Harbour" not in str(connected.details)
    assert code not in str(connected.details)


async def test_a_code_shown_in_a_connected_chat_is_used_up(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    code = await make_code(client, world)
    seen = await call(client, world, "bot", "PUT", chat_url(source), json={"connect_code": code})
    assert seen.status_code == 200
    other = await call(client, world, "bot", "PUT", chat_url(source, chat_id="-9"), json={"connect_code": code})
    assert (other.status_code, _code(other)) == (422, "connect_code_invalid")
    assert await conversation_of(db_session, source, "-9") is None


async def test_a_code_never_appears_in_an_error_or_the_audit(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    code = await make_code(client, world)
    long = f"Here is the code for the harbour group, please use it soon: {code}"
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={"connect_code": long})
    assert resp.status_code == 422
    assert code not in resp.text
    (made,) = [
        r
        for r in await _events(db_session, "conversation_connect_code_created")
        if r.user_id == world.user("author").id
    ]
    assert made.details["access"] is None
    assert code not in str(made.details)


async def test_a_code_expires_after_thirty_minutes(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    source = await create_source(client, world)
    code = await make_code(client, world)
    row = await db_session.scalar(select(ConnectCode).where(ConnectCode.code_hash == hash_code(code)))
    assert row is not None
    assert timedelta(minutes=29) < row.expires_at - datetime.now(UTC) <= timedelta(minutes=30)
    await db_session.execute(
        update(ConnectCode).where(ConnectCode.id == row.id).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={"connect_code": code})
    assert (resp.status_code, _code(resp)) == (422, "connect_code_invalid")
    assert await conversation_of(db_session, source) is None


@pytest.mark.parametrize("cause", ["role", "locked", "deleted"])
async def test_a_code_dies_with_the_rights_of_who_made_it(
    client: AsyncClient, world: World, db_session: AsyncSession, cause: str
) -> None:
    source = await create_source(client, world)
    code = await make_code(client, world, "deleter")
    if cause == "role":
        role = await db_session.scalar(select(Role).where(Role.name == "CIS Deleter"))
        assert role is not None
        role.permissions = ["view_issues"]
    elif cause == "locked":
        await db_session.execute(update(User).where(User.id == world.user("deleter").id).values(status="locked"))
    else:
        # The account and the agent that works for it.
        await db_session.execute(
            update(User).where(User.works_for_id == world.user("deleter").id).values(works_for_id=None)
        )
        await db_session.delete(await db_session.get(User, world.user("deleter").id))
    await db_session.commit()
    clear_role_cache(db_session)
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={"connect_code": code})
    assert (resp.status_code, _code(resp)) == (422, "connect_code_invalid")
    assert await conversation_of(db_session, source) is None


async def test_who_may_make_a_code(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    url = f"{chats(world)}connect-codes/"
    got = {
        who: (await call(client, world, who, "POST", url, json={})).status_code
        for who in ("author", "manager", "member", "outsider", "issues_only", "bot", "agent", "agent_for_author")
    }
    assert got == {
        "author": 201,
        "manager": 201,
        "member": 403,
        "outsider": 404,
        "issues_only": 404,
        "bot": 404,
        "agent": 403,  # its person may only read
        "agent_for_author": 201,
    }
    newest = await db_session.scalar(select(ConnectCode).order_by(ConnectCode.id.desc()).limit(1))
    assert newest is not None
    assert newest.created_by_id == world.user("author").id  # the person, not the agent


async def test_a_bot_without_the_permission_in_the_codes_project_connects_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    resp = await call(
        client, world, "other_member", "POST", f"/api/v1/projects/{world.other.key}/conversations/connect-codes/"
    )
    assert resp.status_code == 201
    code = resp.json()["code"]
    refused = await call(client, world, "bot", "PUT", chat_url(source), json={"connect_code": code})
    assert refused.status_code == 403
    assert await conversation_of(db_session, source) is None
    row = await db_session.scalar(
        select(ConnectCode).where(ConnectCode.code_hash == hash_code(code)).execution_options(populate_existing=True)
    )
    assert row is not None
    assert row.used_at is None


# ---------------------------------------------------------------------------
# The sender
# ---------------------------------------------------------------------------


async def test_a_source_is_unknown_to_anybody_but_its_account(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    for who in ("stranger_bot", "author", "admin", "bot_for_author"):
        for resp in (
            await call(client, world, who, "PUT", chat_url(source), json={"title": "Taken"}),
            await send(client, world, source, message("1"), bot=who),
            await call(client, world, who, "GET", chat_url(source, "cursor/")),
            await call(client, world, who, "PUT", chat_url(source, "cursor/"), json={"expected": {}, "cursor": {}}),
            await call(client, world, who, "GET", f"{SOURCES}{source['id']}/chats/"),
        ):
            assert (resp.status_code, _code(resp)) == (404, "not_found"), who
            assert "Harbour" not in resp.text
    row = await conversation_of(db_session, source)
    assert row is not None
    assert row.title == "Harbour group"
    refusals = [r for r in await _events(db_session, "conversation_ingest_refused")]
    assert {r.details["code"] for r in refusals if r.user_id == world.user("stranger_bot").id} == {"wrong_account"}


async def test_the_bot_lists_its_chats_and_reads_nothing_else(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    ref = (await connect(client, world, source))["ref"]
    number = int(ref.rsplit("/", 1)[1])
    listed = (await call(client, world, "bot", "GET", f"{SOURCES}{source['id']}/chats/")).json()
    assert [(c["external_chat_id"], c["ref"]) for c in listed["items"]] == [(CHAT_ID, ref)]
    for tail in ("", "passages/", "revisions/", "redactions/"):
        assert (await call(client, world, "bot", "GET", chat(world, number, tail))).status_code == 404
    assert (await call(client, world, "bot", "GET", chats(world))).status_code == 404


async def test_a_paused_source_refuses_every_write(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    url = f"{SOURCES}{source['id']}/"
    await call(client, world, "admin", "PATCH", url, json={"lock_version": source["lock_version"], "status": "paused"})
    for resp in (
        await call(client, world, "bot", "PUT", chat_url(source), json={"title": "New"}),
        await send(client, world, source, message("1")),
        await call(client, world, "bot", "PUT", chat_url(source, "cursor/"), json={"expected": {}, "cursor": {}}),
    ):
        assert (resp.status_code, _code(resp)) == (409, "source_paused")
    assert (await call(client, world, "bot", "GET", chat_url(source, "cursor/"))).status_code == 200


async def test_a_module_switched_off_and_a_lost_role_stop_the_bot(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    role = await db_session.scalar(select(Role).where(Role.name == "CIS Bot"))
    assert role is not None
    role.permissions = ["view_issues"]
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await send(client, world, source, message("1"))).status_code == 403
    assert (await call(client, world, "bot", "GET", f"{SOURCES}{source['id']}/chats/")).json()["items"] == []

    role.permissions = ["ingest_conversations"]
    module = await db_session.scalar(
        select(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations")
    )
    await db_session.delete(module)
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await send(client, world, source, message("1"))).status_code == 404


async def test_facts_follow_the_platform_until_somebody_renames_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    row = await conversation_of(db_session, source)
    assert row is not None
    version = row.lock_version
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={"member_count": 9})
    assert (resp.json()["member_count"], resp.json()["title"]) == (9, "Harbour group")
    row = await conversation_of(db_session, source)
    assert row is not None
    assert row.lock_version == version  # a page somebody has open stays current

    await call(client, world, "bot", "PUT", chat_url(source), json={"title": "Harbour crew"})
    row = await conversation_of(db_session, source)
    assert row is not None
    assert row.title == "Harbour crew"
    renamed = await call(
        client,
        world,
        "author",
        "PATCH",
        chat(world, row.number),
        json={"title": "Internal name", "lock_version": row.lock_version},
    )
    assert renamed.status_code == 200
    shown = await call(client, world, "bot", "PUT", chat_url(source), json={"title": "Harbour team"})
    assert shown.json()["title"] == "Harbour team"
    assert "Internal name" not in shown.text  # the bot reads nothing people wrote here
    row = await conversation_of(db_session, source)
    assert row is not None
    assert row.title == "Internal name"


async def test_a_cursor_moves_only_from_where_the_bot_read_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world)
    await connect(client, world, source)
    url = chat_url(source, "cursor/")
    assert (await call(client, world, "bot", "GET", url)).json() == {"cursor": {"stream": None, "backfill": None}}
    first = await call(client, world, "bot", "PUT", url, json={"expected": {}, "cursor": {"stream": "10"}})
    assert first.status_code == 200
    wrong = await call(client, world, "bot", "PUT", url, json={"expected": {}, "cursor": {"stream": "7"}})
    assert (wrong.status_code, _code(wrong)) == (409, "cursor_conflict")
    row = await conversation_of(db_session, source)
    assert row is not None
    assert row.cursors == {"stream": "10"}
    moved = await call(
        client, world, "bot", "PUT", url, json={"expected": {"stream": "10"}, "cursor": {"stream": "11"}}
    )
    assert moved.json()["cursor"]["stream"] == "11"


async def test_deleting_the_project_takes_its_codes(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import project_purge
    from tests.integration.project_purge_helpers import request_and_purge

    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    await make_code(client, world)
    await request_and_purge(db_session, world.project, world.user("admin"))
    left = await db_session.scalar(
        select(func.count()).select_from(ConnectCode).where(ConnectCode.project_id == world.project.id)
    )
    assert left == 0
