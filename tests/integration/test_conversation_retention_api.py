"""Retention over REST: legal holds, the days of a chat and of a project, and the administrators' preview."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_world import build_chat_world, chat, chat_row, create_chat
from tests.integration.ingest_world import _also
from tests.integration.meeting_world import World, call, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ADMIN = "/api/v1/admin/conversations/retention/"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard, monkeypatch: pytest.MonkeyPatch) -> World:
    await forget_audit_throttle()
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 24)
    monkeypatch.setattr(get_settings(), "conversation_retention_email_months", 36)
    return await build_chat_world(db_session, "CRA")


async def _keepers(db: AsyncSession, world: World, *names: str) -> None:
    """*names* may manage the project, besides what they could do before."""
    role = Role(name=f"{world.prefix} Keeper", permissions=["manage_project"], builtin=0, issues_visibility="own")
    db.add(role)
    await db.flush()
    for name in names:
        await _also(db, world, name, role)
    await db.commit()
    clear_role_cache(db)


async def _holds(db: AsyncSession) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type.like("conversation_legal_hold_%"))
        .order_by(SecurityAuditLog.id)
    )
    return list(rows)


async def _a_chat(client: AsyncClient, world: World, *members: str) -> int:
    return int((await create_chat(client, world, members=["author", *members]))["number"])


# ---------------------------------------------------------------------------
# Legal holds
# ---------------------------------------------------------------------------


async def test_a_hold_is_set_and_cleared_once_each_and_audited(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _keepers(db_session, world, "author")
    number = await _a_chat(client, world)
    url = chat(world, number, "legal-hold/")
    for method, held in (("PUT", True), ("PUT", True), ("DELETE", False), ("DELETE", False)):
        resp = await call(client, world, "author", method, url)
        assert (resp.status_code, resp.json()["legal_hold"]) == (200, held), resp.text
    rows = await _holds(db_session)
    assert [row.event_type for row in rows] == ["conversation_legal_hold_set", "conversation_legal_hold_cleared"]
    assert {row.user_id for row in rows} == {world.user("author").id}
    assert {(row.details["kind"], row.details["number"]) for row in rows} == {("chat", number)}
    assert "Harbour" not in str([row.details for row in rows])


async def test_who_may_not_manage_the_project_sets_no_hold_and_is_not_told(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _keepers(db_session, world, "author")
    number = await _a_chat(client, world, "member", "participant")
    url = chat(world, number, "legal-hold/")
    assert (await call(client, world, "author", "PUT", url)).status_code == 200
    for who, expected in (("member", 403), ("participant", 403), ("outsider", 404), ("other_member", 404), (None, 401)):
        for method in ("PUT", "DELETE"):
            assert (await call(client, world, who, method, url)).status_code == expected, who
    assert (await call(client, world, "member", "GET", chat(world, number))).json()["legal_hold"] is None
    assert (await call(client, world, "author", "GET", chat(world, number))).json()["legal_hold"] is True
    assert len(await _holds(db_session)) == 1


async def test_a_manager_who_is_not_in_the_chat_does_not_find_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _keepers(db_session, world, "member")
    number = await _a_chat(client, world)
    assert (await call(client, world, "member", "PUT", chat(world, number, "legal-hold/"))).status_code == 404


async def test_a_held_chat_is_not_deleted(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    await _keepers(db_session, world, "deleter")
    number = await _a_chat(client, world, "deleter")
    hold = chat(world, number, "legal-hold/")
    assert (await call(client, world, "deleter", "PUT", hold)).status_code == 200
    refused = await call(client, world, "deleter", "DELETE", chat(world, number))
    assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "conversation_on_hold"), refused.text
    assert (await chat_row(db_session, world, number)).legal_hold is True
    assert (await call(client, world, "deleter", "DELETE", hold)).status_code == 200
    assert (await call(client, world, "deleter", "DELETE", chat(world, number))).status_code == 204


async def test_who_is_not_told_of_holds_gets_a_refusal_without_one(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """They may delete, and may not manage the project: neither the code nor the words give the hold away."""
    await _keepers(db_session, world, "author")
    role = await db_session.scalar(select(Role).where(Role.name.like("% Deleter")))
    assert role is not None
    role.permissions = [*role.permissions, "delete_conversations"]
    await db_session.commit()
    number = await _a_chat(client, world, "deleter")
    meeting = (await create_meeting(client, world, "author"))["number"]
    for held, url in (
        (chat(world, number, "legal-hold/"), chat(world, number)),
        (f"{world.base}{meeting}/legal-hold/", f"{world.base}{meeting}/"),
    ):
        assert (await call(client, world, "author", "PUT", held)).status_code == 200
        refused = await call(client, world, "deleter", "DELETE", url)
        assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "conflict"), refused.text
        assert "hold" not in refused.text
        assert (await call(client, world, "author", "DELETE", held)).status_code == 200
        assert (await call(client, world, "deleter", "DELETE", url)).status_code == 204


async def test_a_held_meeting_is_not_deleted(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    await _keepers(db_session, world, "deleter")
    number = (await create_meeting(client, world, "deleter"))["number"]
    url = f"{world.base}{number}/"
    assert (await call(client, world, "deleter", "GET", f"{url}legal-hold/")).json() == {"legal_hold": False}
    assert (await call(client, world, "deleter", "PUT", f"{url}legal-hold/")).json() == {"legal_hold": True}
    refused = await call(client, world, "deleter", "DELETE", url)
    assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "conversation_on_hold"), refused.text
    assert (await call(client, world, "deleter", "GET", f"{url}legal-hold/")).json() == {"legal_hold": True}
    [row] = await _holds(db_session)
    assert row.details["kind"] == "meeting"
    assert (await call(client, world, "deleter", "DELETE", f"{url}legal-hold/")).json() == {"legal_hold": False}
    assert (await call(client, world, "deleter", "DELETE", url)).status_code == 204


async def test_an_agent_is_not_told_of_a_hold_its_person_may_not_see(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _keepers(db_session, world, "agent_for_author")
    number = (await create_meeting(client, world, "author"))["number"]
    url = f"{world.base}{number}/legal-hold/"
    for method in ("GET", "PUT"):
        assert (await call(client, world, "agent_for_author", method, url)).status_code == 403, method


async def test_a_meetings_hold_needs_manage_project(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world, "author"))["number"]
    url = f"{world.base}{number}/legal-hold/"
    for who, expected in (("author", 403), ("outsider", 404), (None, 401)):
        for method in ("GET", "PUT", "DELETE"):
            assert (await call(client, world, who, method, url)).status_code == expected, who


@pytest.mark.parametrize(
    ("keepers", "works_for", "expected"),
    [
        (("agent_for_author", "author"), True, 200),
        (("agent_for_author",), True, 403),  # the person may not
        (("author",), True, 403),  # the agent may not
        (("agent_for_author",), False, 200),  # by its own rights
        ((), False, 403),
    ],
)
async def test_a_hold_through_a_service_account(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    keepers: tuple[str, ...],
    works_for: bool,
    expected: int,
) -> None:
    number = await _a_chat(client, world, "agent_for_author")
    await _keepers(db_session, world, *keepers)
    agent, person = world.user("agent_for_author"), world.user("author").id
    if not works_for:
        agent.works_for_id = None
        await db_session.commit()
    resp = await call(client, world, "agent_for_author", "PUT", chat(world, number, "legal-hold/"))
    assert resp.status_code == expected, resp.text
    rows = await _holds(db_session)
    assert (await chat_row(db_session, world, number)).legal_hold is (expected == 200)
    if expected != 200:
        assert rows == []
        return
    [row] = rows
    assert row.user_id == agent.id
    assert row.details.get("on_behalf_of") == (person if works_for else None)
    assert bool(row.details.get("autonomous")) is not works_for


# ---------------------------------------------------------------------------
# The days of a chat and of a project
# ---------------------------------------------------------------------------


async def test_a_chat_keeps_its_messages_for_fewer_days(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _a_chat(client, world, "deleter")
    url = chat(world, number)

    async def _set(who: str, days: int | None) -> tuple[int, dict]:
        row = await chat_row(db_session, world, number)
        body = {"conversation_retention_days": days, "lock_version": row.lock_version}
        resp = await call(client, world, who, "PATCH", url, json=body)
        return resp.status_code, resp.json()

    # It deletes messages, so it takes who may delete the chat; back to longer needs only managing it.
    assert (await _set("author", 30))[0] == 403
    status, body = await _set("deleter", 30)
    assert (status, body["conversation_retention_days"]) == (200, 30)
    status, body = await _set("deleter", 731)
    assert (status, body["errors"][0]["details"]["max_days"]) == (422, 730)
    assert (await _set("deleter", 0))[0] == 422
    status, body = await _set("author", None)
    assert (status, body["conversation_retention_days"]) == (200, None)


async def test_the_projects_days_need_the_right_to_delete_conversations(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _keepers(db_session, world, "author", "deleter", "agent_for_author", "agent_for_deleter")
    url = f"/api/v1/projects/{world.project.key}/"

    async def _status(who: str, days: int | None) -> int:
        resp = await call(client, world, who, "PATCH", url, json={"conversation_retention_days": days})
        return resp.status_code

    assert await _status("author", 90) == 403
    assert await _status("agent_for_author", 90) == 403
    assert await _status("deleter", 90) == 200
    assert await _status("author", 30) == 403
    # The agent may delete conversations, and so may its person.
    assert await _status("agent_for_deleter", 60) == 200
    world.user("agent_for_deleter").works_for_id = world.user("author").id
    await db_session.commit()
    assert await _status("agent_for_deleter", 30) == 403
    # A longer time, or none, deletes nothing.
    assert await _status("author", 120) == 200
    assert await _status("author", None) == 200
    rows = await db_session.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "project_conversation_retention_changed")
        .order_by(SecurityAuditLog.id)
    )
    by_agent = next(row for row in rows if row.user_id == world.user("agent_for_deleter").id)
    assert by_agent.details["on_behalf_of"] == world.user("deleter").id and by_agent.details["api_key_id"]


async def test_a_project_keeps_its_chats_for_fewer_days(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    url = f"/api/v1/projects/{world.project.key}/"
    setting = "conversation_retention_days"
    assert (await call(client, world, "author", "PATCH", url, json={setting: 30})).status_code == 403
    refused = await call(client, world, "manager", "PATCH", url, json={setting: 731})
    assert refused.status_code == 422, refused.text
    for days in (30, 30, None):
        resp = await call(client, world, "manager", "PATCH", url, json={setting: days})
        assert (resp.status_code, resp.json()[setting]) == (200, days), resp.text
    # Another setting leaves it alone.
    await call(client, world, "manager", "PATCH", url, json={setting: 45})
    other = await call(client, world, "manager", "PATCH", url, json={"description": "The harbour"})
    assert other.json()[setting] == 45
    rows = await db_session.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "project_conversation_retention_changed")
        .order_by(SecurityAuditLog.id)
    )
    assert [(row.details["old"], row.details["new"]) for row in rows] == [(None, 30), (30, None), (None, 45)]


# ---------------------------------------------------------------------------
# The administrators' preview
# ---------------------------------------------------------------------------


async def test_only_an_administrator_sees_what_the_next_run_deletes(client: AsyncClient, world: World) -> None:
    for who, expected in ((None, 401), ("outsider", 403), ("author", 403), ("manager", 403), ("agent", 403)):
        assert (await call(client, world, who, "GET", ADMIN)).status_code == expected, who
    resp = await call(client, world, "admin", "GET", ADMIN)
    assert resp.status_code == 200, resp.text
    assert resp.json()["settings"] == {"chat_months": 24, "email_months": 36, "meeting_months": 0}
    assert resp.json()["next_run_at"].endswith("03:20:00Z")
