"""Fresh meeting-write permissions and the audit trail of a hidden write."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.core.exceptions import PermissionDeniedError
from specivo.models.meeting import Meeting
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import meeting_access, meeting_visibility
from specivo.services.permission_service import Permission
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle, join
from tests.integration.project_purge_helpers import clean_conversations

pytestmark = pytest.mark.integration
_WRITE = (Permission.MANAGE_MEETINGS, Permission.DELETE_MEETINGS)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MWP")


@pytest.fixture
async def committed_meeting(db_engine: AsyncEngine) -> AsyncIterator[tuple[Project, User, Role, Meeting]]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory.begin() as session:
        project = ProjectFactory.build(key="MWPC", identifier="mwp-committed")
        user = UserFactory.build(login="mwp_writer")
        role = Role(
            name="Meeting write recheck role", permissions=[str(p) for p in (Permission.VIEW_MEETINGS, *_WRITE)]
        )
        session.add_all((project, user, role))
        await session.flush()
        session.add(EnabledModule(project_id=project.id, name="meetings"))
        await join(session, user, project, role)
        meeting = await add_meeting(session, project_id=project.id, author_id=user.id)
    try:
        yield project, user, role, meeting
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Project).where(Project.id == project.id))
            await clean_conversations(session, project.id)
            await session.execute(delete(User).where(User.id == user.id))
            await session.execute(delete(Role).where(Role.id == role.id))


@pytest.mark.serial
@pytest.mark.parametrize("permission", _WRITE)
async def test_meeting_write_check_uses_permissions_committed_while_waiting_for_the_lock(
    db_engine: AsyncEngine,
    committed_meeting: tuple[Project, User, Role, Meeting],
    monkeypatch: pytest.MonkeyPatch,
    permission: Permission,
) -> None:
    project, user, role, meeting = committed_meeting
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    started = asyncio.Event()
    real_lock = meeting_access.lock_meeting

    async def lock(session: AsyncSession, row: Meeting) -> None:
        started.set()
        await real_lock(session, row)

    monkeypatch.setattr(meeting_access, "lock_meeting", lock)
    async with factory() as verifier, factory() as revoker:
        actor = await verifier.get_one(User, user.id)
        target = await verifier.get_one(Meeting, meeting.id)
        await meeting_access.require_access(verifier, actor, project, permission)

        await revoker.get_one(Meeting, meeting.id, with_for_update=True)
        check = asyncio.create_task(meeting_access.recheck_under_lock(verifier, actor, permission, target))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert not check.done()
            remaining = [str(p) for p in (Permission.VIEW_MEETINGS, *_WRITE) if p != permission]
            await revoker.execute(update(Role).where(Role.id == role.id).values(permissions=remaining))
            await revoker.commit()

            with pytest.raises(PermissionDeniedError) as refused:
                await asyncio.wait_for(check, timeout=5)
            assert refused.value.status_code == 403
            assert await meeting_visibility.is_visible(verifier, target, actor)
        finally:
            if not check.done():
                check.cancel()
                with suppress(asyncio.CancelledError):
                    await check


async def test_agent_refused_at_the_view_permission_gate_is_audited_once(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world, title="Private scheduling detail")
    person = world.user("author")
    actor = world.user("agent_for_author")
    member_id = select(Member.id).where(Member.project_id == world.project.id, Member.user_id == person.id)
    issues_only = select(Role.id).where(Role.name == f"{world.prefix} Issues only").scalar_subquery()
    await db_session.execute(update(MemberRole).where(MemberRole.member_id.in_(member_id)).values(role_id=issues_only))
    await db_session.commit()
    await forget_audit_throttle()

    who = "agent_for_author"
    url = f"{world.base}{meeting['number']}/"
    body = {"title": "Changed title", "lock_version": meeting["lock_version"]}
    missing = await call(client, world, who, "PATCH", f"{world.base}999999/", json=body)
    audits = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    assert (await call(client, world, who, "GET", url)).status_code == 404
    assert await db_session.scalar(only_own_audit_rows(audits)) is None
    first = await call(client, world, who, "PATCH", url, json=body)
    repeated = await call(client, world, who, "PATCH", url, json=body)
    assert first.status_code == repeated.status_code == missing.status_code == 404
    assert first.json() == repeated.json() == missing.json()
    assert await db_session.scalar(select(Meeting.title).where(Meeting.id == meeting["id"])) == meeting["title"]

    rows = (await db_session.scalars(only_own_audit_rows(audits))).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.project_id == world.project.id
    assert row.permission == "manage_meetings"
    assert row.resource_type is None and row.resource_id is None
    assert row.details["reason"] == "on_behalf_of_not_permitted"
    assert row.details["on_behalf_of"] == person.id
    assert set(row.details) == {"reason", "on_behalf_of", "api_key_id"}
