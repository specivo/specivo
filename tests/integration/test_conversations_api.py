"""Chats over REST: create, list and its filters, change, members, messages by time and number, audit, events."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from specivo.conversations import api as conversations
from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation, ConversationMember, ProjectCounter, Thread
from specivo.conversations.models.passage import Passage
from specivo.conversations.schemas.conversation import ConversationCreate, ConversationUpdate, MembersReplace
from specivo.conversations.schemas.transcript_review import PassageEditIn
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.models.client import Client, ClientProject
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.services import acting_principal, project_purge
from specivo.services.api_key_service import ApiKeyService
from specivo.services.passage_link_rules import link_conversation
from specivo.testing.factories.project import ProjectFactory
from specivo.testing.factories.user import AdminUserFactory
from tests.integration.chat_world import (
    SENT,
    TITLE,
    add_message,
    build_chat_world,
    chat,
    chat_row,
    chats,
    create_chat,
)
from tests.integration.meeting_world import World, call
from tests.integration.project_purge_helpers import clean_conversations, wait_on_lock

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_chat_world(db_session, "CVR")


def _member(world: World, name: str, role: str = "member") -> dict:
    return {"user_id": world.user(name).id, "role": role}


async def _put(client: AsyncClient, world: World, who: str, number: int, members: list[dict], **more: object):
    """*who* sends the list at the current version unless *more* names one."""
    if "lock_version" not in more:
        more["lock_version"] = (await call(client, world, "admin", "GET", chat(world, number))).json()["lock_version"]
    body = {"members": members, **more}
    return await call(client, world, who, "PUT", chat(world, number, "members/"), json=body)


# ---------------------------------------------------------------------------
# Create, change, delete
# ---------------------------------------------------------------------------


async def test_create_makes_the_author_owner_and_members_the_default(client: AsyncClient, world: World) -> None:
    made = await create_chat(client, world, title="  Harbour \n rollout ", members=["participant"])
    assert (made["ref"], made["kind"], made["number"]) == (f"chat:{world.project.key}/1", "chat", 1)
    assert (made["title"], made["access"], made["status"]) == ("Harbour rollout", "members", "active")
    assert made["author"]["id"] == world.user("author").id
    assert [(m["user"]["id"], m["role"], m["origin"]) for m in made["members"]] == [
        (world.user("participant").id, "member", "person"),
        (world.user("author").id, "owner", "person"),
    ]
    assert (await create_chat(client, world))["number"] == 2


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"title": " \n "},
        {"title": "x" * 256},
        {"title": "x", "access": "public"},
        {"title": "x", "members": [{"user_id": 2_000_000_000}]},
        {"title": "x", "members": [{"user_id": 99_000_000_000}]},
        {"title": "x", "client_id": 3},
        {"title": "x", "status": "pending"},
    ],
)
async def test_create_refuses_a_bad_body(client: AsyncClient, world: World, body: dict) -> None:
    assert (await call(client, world, "author", "POST", chats(world), json=body)).status_code == 422
    assert (await call(client, world, "author", "GET", chats(world))).json()["total_count"] == 0


async def test_update_needs_the_current_version(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    made = await create_chat(client, world)
    path, version = chat(world, made["number"]), made["lock_version"]
    assert (await call(client, world, "author", "PATCH", path, json={"title": "New"})).status_code == 422
    first = await call(client, world, "author", "PATCH", path, json={"title": "New", "lock_version": version})
    assert first.status_code == 200 and first.json()["title"] == "New" and first.json()["lock_version"] > version
    stale = await call(client, world, "author", "PATCH", path, json={"title": "Old", "lock_version": version})
    assert (stale.status_code, stale.json()["errors"][0]["code"]) == (409, "conflict_lock_version")
    now = first.json()["lock_version"]
    same = await call(client, world, "author", "PATCH", path, json={"title": "New", "lock_version": now})
    assert same.json()["lock_version"] == now  # nothing changed, nothing written
    assert (
        await call(client, world, "author", "PATCH", path, json={"title": None, "lock_version": now})
    ).status_code == 422
    archived = await call(client, world, "author", "PATCH", path, json={"status": "archived", "lock_version": now})
    assert archived.json()["status"] == "archived"
    row = await chat_row(db_session, world, made["number"])
    assert (row.title, row.status) == ("New", "archived")


async def test_a_pending_chat_keeps_its_status(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    made = await create_chat(client, world)
    row = await chat_row(db_session, world, made["number"])
    row.status = "pending"
    await db_session.commit()
    # Not archived either: a second change could then make it active without a confirmation.
    for status in ("active", "paused", "archived"):
        body = {"status": status, "lock_version": row.lock_version}
        assert (await call(client, world, "author", "PATCH", chat(world, 1), json=body)).status_code == 422
    assert (await chat_row(db_session, world, 1)).status == "pending"


@pytest.mark.serial
async def test_delete_removes_everything_of_the_chat(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world, "deleter")
    row = await chat_row(db_session, world, made["number"])
    await add_message(db_session, row)
    conversation_id = row.id
    assert (await call(client, world, "deleter", "DELETE", chat(world, 1))).status_code == 204
    for model, column in (
        (Conversation, Conversation.id),
        (ConversationMember, ConversationMember.conversation_id),
        (Passage, Passage.conversation_id),
    ):
        found = await db_session.scalar(select(func.count()).select_from(model).where(column == conversation_id))
        assert found == 0, model
    assert (await create_chat(client, world))["number"] == 2  # a number is never used again


@pytest.mark.serial
async def test_a_projects_delete_takes_its_chats(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    _test_connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    factory = async_sessionmaker(_test_connection, expire_on_commit=False)
    made = await create_chat(client, world)
    row = await chat_row(db_session, world, made["number"])
    await add_message(db_session, row)
    project_id, conversation_id = world.project.id, row.id
    await db_session.commit()
    assert (await call(client, world, "admin", "DELETE", f"/api/v1/projects/{world.project.key}/")).status_code == 204
    assert (await call(client, world, "author", "GET", chat(world, 1))).status_code == 404
    assert await conversations.ids_of_project(db_session, project_id) == [conversation_id]
    await project_purge.ProjectPurger(factory, project_id, batch_size=1).run()
    for model in (Conversation, ProjectCounter):
        assert (
            await db_session.scalar(select(func.count()).select_from(model).where(model.project_id == project_id)) == 0
        )
    assert await db_session.scalar(select(func.count()).where(Passage.conversation_id == conversation_id)) == 0


async def test_a_chat_is_not_made_in_a_project_that_is_gone(db_session: AsyncSession, world: World) -> None:
    service, gone = conversations.ConversationService(), 987_650_001
    with pytest.raises(NotFoundError):
        await service.create(db_session, gone, ConversationCreate(title="Late"), world.user("author"))
    assert await db_session.scalar(select(func.count()).where(Conversation.project_id == gone)) == 0


@pytest.mark.serial
async def test_a_project_delete_and_a_new_chat_wait_for_each_other(db_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """The write that already holds the project lock finishes; the late write is refused."""
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    make = async_sessionmaker(db_engine, expire_on_commit=False)
    project = ProjectFactory.build(key="CVRACE", identifier="cvrace", name="Race")
    admin = AdminUserFactory.build(login="purge_race_admin")
    async with make.begin() as session:
        session.add_all((project, admin))
    try:
        async with make() as writer, make() as deleter, make() as late:
            assert await ports.access().lock_project(writer, project.id)
            first = await conversations.create(writer, kind="chat", project_id=project.id, access="members")
            deleting_pid = await deleter.scalar(text("SELECT pg_backend_pid()"))
            assert deleting_pid is not None
            deleting = asyncio.create_task(project_purge.request_purge(deleter, project, admin, None))
            await wait_on_lock(db_engine, deleting_pid)
            await writer.commit()
            await asyncio.wait_for(deleting, timeout=5)
            assert await conversations.ids_of_project(deleter, project.id) == [first.id]
            late_pid = await late.scalar(text("SELECT pg_backend_pid()"))
            assert late_pid is not None
            waiting = asyncio.create_task(ports.access().lock_project(late, project.id))
            await wait_on_lock(db_engine, late_pid)
            await deleter.commit()
            assert await asyncio.wait_for(waiting, timeout=5) is False
        await project_purge.purge(db_engine, project.id)
        async with make() as check:
            assert await conversations.ids_of_project(check, project.id) == []
            assert await check.get(Project, project.id) is None
    finally:
        async with make.begin() as session:
            await clean_conversations(session, project.id)
            await session.execute(delete(Project).where(Project.id == project.id))
            await session.execute(delete(User).where(User.id == admin.id))


async def test_a_write_checks_membership_and_permission_again_under_the_lock(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The service gets a chat a route found earlier; what changed since refuses the write."""
    made = await create_chat(client, world, members=["participant"])
    row, service = await chat_row(db_session, world, 1), conversations.ConversationService()
    title = ConversationUpdate(title="Mine", lock_version=made["lock_version"])
    people = MembersReplace(members=[_member(world, "participant", "owner")], lock_version=made["lock_version"])
    # "scoped" may manage chats but is not in this one; "participant" is in it and may only read.
    for who, refusal in (("scoped", NotFoundError), ("participant", PermissionDeniedError)):
        actor = world.user(who)
        with pytest.raises(refusal):
            await service.update(db_session, row, title, actor)
        with pytest.raises(refusal):
            await service.replace_members(db_session, row, people, actor)
        with pytest.raises(refusal):
            await service.delete(db_session, row, actor)
    after = (await call(client, world, "author", "GET", chat(world, 1))).json()
    assert (after["title"], after["members"]) == (made["title"], made["members"])


@pytest.mark.serial
@pytest.mark.parametrize(
    ("status", "demote", "by_key", "allowed"),
    [
        ("active", True, False, False),
        ("locked", False, False, False),
        ("deactivated", False, True, False),
        ("locked", False, True, True),
    ],
    ids=["admin-demoted", "session-locked", "key-deactivated", "key-locked"],
)
async def test_chat_write_rechecks_account_changes_committed_while_waiting(
    db_engine: AsyncEngine, status: str, demote: bool, by_key: bool, allowed: bool
) -> None:
    make = async_sessionmaker(db_engine, expire_on_commit=False)
    project = ProjectFactory.build(modules=("conversations",))
    admin = AdminUserFactory.build()
    async with make.begin() as setup:
        setup.add_all((project, admin))
        await setup.flush()
        row = await conversations.create(setup, kind="chat", project_id=project.id, title="Original title")
        key, _ = await ApiKeyService().create_key(setup, admin.id, "Chat writer")

    try:
        async with make() as writer, make() as editor:
            await editor.get_one(Conversation, row.id, with_for_update=True)
            account = await editor.get_one(User, admin.id)
            account.status = status
            account.is_admin = not demote
            await editor.flush()

            actor = await writer.get_one(User, admin.id)
            assert actor.is_admin and actor.status == "active"
            target = await conversations.get(writer, row.id)
            backend = await writer.scalar(text("SELECT pg_backend_pid()"))
            assert backend is not None
            channel = (
                acting_principal.bound(acting_principal.resolve(actor, key))
                if by_key
                else acting_principal.for_user(actor.id)
            )
            data = ConversationUpdate(title="Revised title", lock_version=target.lock_version)
            with channel:
                writing = asyncio.create_task(conversations.ConversationService().update(writer, target, data, actor))
            try:
                await wait_on_lock(db_engine, backend)
                await editor.commit()
                if allowed:
                    assert (await asyncio.wait_for(writing, timeout=5)).title == data.title
                    await writer.commit()
                else:
                    with pytest.raises(NotFoundError):
                        await asyncio.wait_for(writing, timeout=5)
                    await writer.rollback()
                stored = await writer.scalar(select(Conversation.title).where(Conversation.id == row.id))
                assert stored == (data.title if allowed else row.title)
            finally:
                if not writing.done():
                    writing.cancel()
                    with suppress(asyncio.CancelledError):
                        await writing
    finally:
        async with make.begin() as cleanup:
            await clean_conversations(cleanup, project.id)
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))


async def test_audit_rows_and_events_hold_no_words(
    client: AsyncClient, db_session: AsyncSession, world: World, realtime_recorder
) -> None:
    made = await create_chat(client, world, "deleter", members=["participant"])
    row_id = (await chat_row(db_session, world, 1)).id
    patched = await call(
        client,
        world,
        "deleter",
        "PATCH",
        chat(world, 1),
        json={"title": "Renamed", "lock_version": made["lock_version"]},
    )
    assert patched.status_code == 200
    put = await _put(client, world, "deleter", 1, [_member(world, "deleter", "owner"), _member(world, "member")])
    assert put.status_code == 200, put.text
    assert (await call(client, world, "deleter", "DELETE", chat(world, 1))).status_code == 204

    rows = list(
        await db_session.scalars(
            select(SecurityAuditLog)
            .where(SecurityAuditLog.resource_type == "conversation", SecurityAuditLog.resource_id == row_id)
            .order_by(SecurityAuditLog.id)
        )
    )
    assert [r.event_type for r in rows] == [
        "conversation_connected",
        "conversation_updated",
        "conversation_members_changed",
        "conversation_deleted",
    ]
    assert rows[1].details["changed"] == ["title"]
    assert rows[2].details["added"] == [world.user("member").id]
    assert rows[2].details["removed"] == [world.user("participant").id]
    assert rows[2].details["origin"] == "person"
    for row in rows:
        assert (row.project_id, row.user_id) == (world.project.id, world.user("deleter").id)
        assert row.details["number"] == 1 and row.details["api_key_id"]
        assert TITLE not in str(row.details) and "Renamed" not in str(row.details)

    events = [e for e in realtime_recorder.flush() if e.type == MessageType.CONVERSATION_UPDATED]
    assert [e.payload["changed"] for e in events] == [["created"], ["title"], ["members"], ["deleted"]]
    lost, kept = f"user:{world.user('participant').id}", f"user:{world.user('member').id}"
    assert lost in events[2].topics and kept in events[2].topics  # before and after the change
    assert lost not in events[3].topics
    for event in events:
        assert f"user:{world.user('manager').id}" not in event.topics
        assert TITLE not in str(event.payload) and "Renamed" not in str(event.payload)


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


async def test_the_last_owner_stays(client: AsyncClient, world: World) -> None:
    made = await create_chat(client, world, members=["participant"])
    for members in ([], [_member(world, "participant")], [_member(world, "author")]):
        resp = await _put(client, world, "author", 1, members)
        assert resp.status_code == 422, members
    assert (await call(client, world, "author", "GET", chat(world, 1))).json()["members"] == made["members"]
    handed = await _put(client, world, "author", 1, [_member(world, "participant", "owner")])
    assert [(m["user"]["id"], m["role"]) for m in handed.json()["members"]] == [(world.user("participant").id, "owner")]
    # The author opens the chat also when no longer a member.
    assert (await call(client, world, "author", "GET", chat(world, 1))).status_code == 200


async def _attempts(client: AsyncClient, world: World, who: str, number: int = 1) -> dict[str, int]:
    """What *who* may do in a chat owned by ``author`` with the members ``deleter`` and ``participant``.

    Refused changes only: one that succeeds changes the chat.
    """
    author, deleter = _member(world, "author", "owner"), _member(world, "deleter")
    participant = _member(world, "participant")
    promoted = _member(world, "participant", "owner")
    lists = {
        "remove an owner": [deleter, promoted],
        "demote an owner": [_member(world, "author"), deleter, promoted],
        "make an owner": [author, deleter, promoted],
        "add an owner": [author, deleter, participant, _member(world, "member", "owner")],
        "leave no owner": [deleter, participant],
    }
    out = {name: (await _put(client, world, who, number, members)).status_code for name, members in lists.items()}
    version = (await call(client, world, who, "GET", chat(world, number))).json()["lock_version"]
    body = {"access": "project", "lock_version": version}
    out["open to the project"] = (await call(client, world, who, "PATCH", chat(world, number), json=body)).status_code
    return out


async def test_a_member_who_is_no_owner_keeps_the_rest_of_the_rights(client: AsyncClient, world: World) -> None:
    """``deleter`` holds the manage permission and is a plain member."""
    made = await create_chat(client, world, members=["deleter", "participant"])
    assert set((await _attempts(client, world, "deleter")).values()) == {403}
    after = (await call(client, world, "author", "GET", chat(world, 1))).json()
    assert (after["members"], after["access"]) == (made["members"], "members")

    author, deleter = _member(world, "author", "owner"), _member(world, "deleter")
    for members in ([author, deleter], [author, deleter, _member(world, "member")]):
        assert (await _put(client, world, "deleter", 1, members)).status_code == 200
    version = (await call(client, world, "deleter", "GET", chat(world, 1))).json()["lock_version"]
    # The access may be sent along unchanged.
    body = {"title": "Renamed", "status": "archived", "access": "members", "lock_version": version}
    changed = await call(client, world, "deleter", "PATCH", chat(world, 1), json=body)
    assert (changed.status_code, changed.json()["title"]) == (200, "Renamed")


@pytest.mark.parametrize("who", ["author", "admin"])
async def test_owners_and_administrators_change_owners_and_access(client: AsyncClient, world: World, who: str) -> None:
    await create_chat(client, world, members=["deleter"])
    both = [_member(world, "author", "owner"), _member(world, "deleter", "owner")]
    assert (await _put(client, world, who, 1, both)).status_code == 200
    handed = await _put(client, world, who, 1, [_member(world, "deleter", "owner")])
    assert handed.status_code == 200
    # The author still opens the chat, but is no owner any more.
    version = handed.json()["lock_version"]
    body = {"access": "project", "lock_version": version}
    resp = await call(client, world, who, "PATCH", chat(world, 1), json=body)
    assert resp.status_code == (403 if who == "author" else 200)


async def test_a_chat_without_owners_is_left_to_administrators(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world, members=["deleter", "participant"])
    row = await chat_row(db_session, world, 1)
    await db_session.execute(
        delete(ConversationMember).where(
            ConversationMember.conversation_id == row.id, ConversationMember.role == "owner"
        )
    )
    row.author_id = None  # what deleting the author's account leaves
    await db_session.commit()
    deleter, participant = _member(world, "deleter"), _member(world, "participant")
    own = await _put(client, world, "deleter", 1, [_member(world, "deleter", "owner"), participant])
    assert own.status_code == 403
    assert (await _put(client, world, "deleter", 1, [deleter])).status_code == 200  # plain members still move
    fixed = await _put(client, world, "admin", 1, [_member(world, "deleter", "owner")])
    assert fixed.status_code == 200
    assert [(m["user"]["id"], m["role"]) for m in fixed.json()["members"]] == [(world.user("deleter").id, "owner")]


async def test_a_deactivated_owner_can_be_replaced_by_an_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world, members=["deleter"])
    world.user("author").status = "locked"
    await db_session.commit()
    wanted = [_member(world, "deleter", "owner")]
    assert (await _put(client, world, "deleter", 1, wanted)).status_code == 403
    assert (await _put(client, world, "admin", 1, wanted)).status_code == 200


async def test_the_owner_right_is_read_again_under_the_lock(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.conversations import access

    await create_chat(client, world, members=["deleter"])
    row = await chat_row(db_session, world, 1)
    real = access.lock

    async def demoted_meanwhile(session, conversation):
        locked = await real(session, conversation)
        await session.execute(
            update(ConversationMember)
            .where(ConversationMember.conversation_id == row.id, ConversationMember.user_id == world.user("author").id)
            .values(role="member")
        )
        return locked

    version = (await call(client, world, "author", "GET", chat(world, 1))).json()["lock_version"]
    monkeypatch.setattr(access, "lock", demoted_meanwhile)
    body = {"access": "project", "lock_version": version}
    assert (await call(client, world, "author", "PATCH", chat(world, 1), json=body)).status_code == 403


async def test_a_member_list_needs_its_version(client: AsyncClient, world: World) -> None:
    await create_chat(client, world)
    body = {"members": [_member(world, "author", "owner")]}
    assert (await call(client, world, "author", "PUT", chat(world, 1, "members/"), json=body)).status_code == 422


async def test_members_are_known_people_named_once(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    made = await create_chat(client, world)
    owner = _member(world, "author", "owner")
    for extra in ([{"user_id": 2_000_000_000}], [owner], [_member(world, "member", "admin")]):
        assert (await _put(client, world, "author", 1, [owner, *extra])).status_code == 422
    locked = world.user("member")
    locked.status = "locked"
    await db_session.commit()
    assert (await _put(client, world, "author", 1, [owner, _member(world, "member")])).status_code == 422
    stale = await _put(client, world, "author", 1, [owner], lock_version=made["lock_version"] + 5)
    assert stale.status_code == 409


async def test_a_member_change_moves_the_version_and_a_role_given_by_hand_is_a_persons(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world)
    row = await chat_row(db_session, world, 1)
    db_session.add(
        ConversationMember(
            conversation_id=row.id, user_id=world.user("member").id, role="member", origin="verified_identity"
        )
    )
    await db_session.commit()
    people = [_member(world, "author", "owner"), _member(world, "member", "owner"), _member(world, "participant")]
    changed = (await _put(client, world, "author", 1, people, lock_version=made["lock_version"])).json()
    assert changed["lock_version"] > made["lock_version"]
    assert {m["user"]["id"]: (m["role"], m["origin"]) for m in changed["members"]} == {
        world.user("author").id: ("owner", "person"),
        world.user("member").id: ("owner", "person"),  # no longer the link's to take back
        world.user("participant").id: ("member", "person"),
    }
    same = (await _put(client, world, "author", 1, people)).json()
    assert same["lock_version"] == changed["lock_version"]


async def test_a_member_the_caller_cannot_name_stays(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Naming a hidden member gets the answer of an unknown user, so it does not tell who is in the chat."""
    from specivo.services import nameable_users

    await create_chat(client, world, members=["participant", "member"])
    hidden = world.user("member").id
    real = nameable_users.listable_by_viewers

    async def _without(session, reader, user_ids):
        return {uid: user for uid, user in (await real(session, reader, user_ids)).items() if uid != hidden}

    monkeypatch.setattr(nameable_users, "listable_by_viewers", _without)
    owner = _member(world, "author", "owner")
    named = await _put(client, world, "author", 1, [owner, _member(world, "member")])
    unknown = await _put(client, world, "author", 1, [owner, {"user_id": 2_000_000_000}])
    assert (named.status_code, named.json()["errors"][0]["message"]) == (422, unknown.json()["errors"][0]["message"])
    assert (await _put(client, world, "author", 1, [owner])).status_code == 200
    left = await db_session.scalars(select(ConversationMember.user_id))
    assert set(left) >= {hidden, world.user("author").id}
    assert world.user("participant").id not in set(await db_session.scalars(select(ConversationMember.user_id)))


async def test_concurrent_creates_get_different_numbers(db_engine) -> None:
    """Two transactions take the project's counter at once: the second waits and gets the next number."""
    make = async_sessionmaker(db_engine, expire_on_commit=False)
    project_id = 876_501

    async def _create(session: AsyncSession) -> int:
        row = await conversations.create(session, kind="chat", project_id=project_id, access="members")
        return row.number

    try:
        async with make() as first, make() as second:
            one = await _create(first)
            waiting = asyncio.create_task(_create(second))
            await asyncio.sleep(0.2)
            assert not waiting.done()
            await first.commit()
            assert [one, await waiting] == [1, 2]
            await second.commit()
    finally:
        async with make() as session:
            await clean_conversations(session, project_id)
            await session.commit()


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------


async def test_the_list_filters_and_orders_by_activity(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    for title in ("Alpha", "100% beta", "Gamma"):
        await create_chat(client, world, title=title)
    rows = [await chat_row(db_session, world, n) for n in (1, 2, 3)]
    # 20:00 UTC on the 3rd is the 4th in Bangkok, where the reader is.
    rows[0].last_message_at = datetime(2026, 12, 3, 20, 0, tzinfo=UTC)
    rows[1].last_message_at = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)
    rows[2].last_message_at = datetime(2026, 12, 5, 5, 0, tzinfo=UTC)
    harbour = Client(name="Harbour Lines", key="harbour-lines")
    db_session.add(harbour)
    await db_session.flush()
    db_session.add(ClientProject(client_id=harbour.id, project_id=world.project.id))
    rows[1].client_id, rows[2].status = harbour.id, "paused"
    db_session.add(Conversation(kind="email", project_id=world.project.id, number=1, title="Mail", access="project"))
    world.user("author").timezone = "Asia/Bangkok"
    await db_session.commit()

    async def _titles(**params: object) -> list[str]:
        resp = await call(client, world, "author", "GET", chats(world), params=params)
        assert resp.status_code == 200, resp.text
        assert resp.json()["total_count"] == len(resp.json()["items"])
        return [item["title"] for item in resp.json()["items"]]

    assert await _titles(kind="chat") == ["Gamma", "Alpha", "100% beta"]
    assert await _titles(kind="email") == ["Mail"]
    assert set(await _titles()) == {"Gamma", "Alpha", "100% beta", "Mail"}
    assert await _titles(**{"from": "2026-12-04", "to": "2026-12-04"}) == ["Alpha"]
    assert await _titles(kind="chat", to="2026-12-03") == ["100% beta"]
    assert await _titles(client=harbour.id) == ["100% beta"]
    assert await _titles(client=harbour.id + 1) == []
    assert await _titles(status="paused") == ["Gamma"]
    assert await _titles(q="0%") == ["100% beta"]
    assert await _titles(q="_") == []
    paged = await call(client, world, "author", "GET", f"{chats(world)}?kind=chat&limit=1&offset=1")
    assert (paged.json()["total_count"], [i["title"] for i in paged.json()["items"]]) == (3, ["Alpha"])
    for bad in ("kind=meeting", "status=open", "from=soon", "client=0", "limit=0"):
        assert (await call(client, world, "author", "GET", f"{chats(world)}?{bad}")).status_code == 422, bad


@pytest.mark.serial
async def test_messages_by_time_and_by_number(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await create_chat(client, world)
    row = await chat_row(db_session, world, 1)
    topic = Thread(conversation_id=row.id, title="Deliveries")
    db_session.add(topic)
    await db_session.flush()
    await add_message(db_session, row, "First", at=SENT)
    await add_message(db_session, row, "Third", at=SENT + timedelta(hours=2), thread=topic, speaker="Lee")
    await add_message(db_session, row, "Second, late", at=SENT + timedelta(hours=1))
    await add_message(db_session, row, "Next day", at=SENT + timedelta(days=1), speaker=None)

    async def _numbers(**params: object) -> list[int]:
        resp = await call(client, world, "author", "GET", chat(world, 1, "passages/"), params=params)
        assert resp.status_code == 200, resp.text
        return [item["number"] for item in resp.json()["items"]]

    assert await _numbers() == [1, 3, 2, 4]
    assert await _numbers(order="number") == [1, 2, 3, 4]
    assert await _numbers(from_number=3) == [3, 2, 4]
    assert await _numbers(from_number=3, order="number") == [3, 4]
    assert await _numbers(limit=2, offset=1) == [3, 2]
    assert await _numbers(since="2026-12-03T04:00:00+00:00") == [3, 2, 4]
    assert await _numbers(until="2026-12-03T04:00:00+00:00") == [1, 3]
    assert await _numbers(since="2026-12-04") == [4]
    assert await _numbers(until="2026-12-03") == [1, 3, 2]
    assert await _numbers(thread=topic.id) == [2]
    assert await _numbers(speaker="Lee") == [2]
    assert await _numbers(q="late") == [3]
    item = (await call(client, world, "author", "GET", chat(world, 1, "passages/?thread=" + str(topic.id)))).json()
    [shown] = item["items"]
    assert shown["thread"] == {"id": topic.id, "title": "Deliveries"}
    assert (shown["speaker"], shown["speaker_name"], shown["text_origin"]) == ("Lee", "Lee", "typed")
    for bad in ("thread=99999999999999999999", "from_number=99", "order=position", "since=soon"):
        assert (await call(client, world, "author", "GET", chat(world, 1, f"passages/?{bad}"))).status_code == 422, bad


# ---------------------------------------------------------------------------
# What a chat does not take
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_a_chat_is_not_reviewed_like_a_transcript(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world)
    row = await chat_row(db_session, world, 1)
    passage = await add_message(db_session, row, "As sent")
    review, author = conversations.TranscriptReviewService(), world.user("author")
    with acting_principal.signed_in(author.id), pytest.raises(AppError) as refused:
        await review.edit(db_session, row, 1, PassageEditIn(text="Changed", lock_version=passage.lock_version), author)
    assert refused.value.code == "not_reviewable"
    with acting_principal.signed_in(author.id), pytest.raises(AppError) as refused:
        await review.verify(db_session, row, author)
    assert refused.value.code == "not_reviewable"
    await db_session.refresh(passage)
    assert passage.text == "As sent"


@pytest.mark.serial
async def test_the_issue_key_rule_makes_no_link_from_a_chat(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from tests.integration.meeting_world import add_issue

    issue = await add_issue(db_session, world, "Crane")
    await create_chat(client, world)
    row = await chat_row(db_session, world, 1)
    await add_message(db_session, row, f"See {world.project.key}-{issue.sequence_number}")
    assert await link_conversation(db_session, row.id) is None
    found = select(func.count()).select_from(PassageLink).where(PassageLink.conversation_id == row.id)
    assert await db_session.scalar(found) == 0
