"""Meeting series writes use the permissions available after waiting for the row lock."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesSpeaker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.meeting import MeetingUpdate
from specivo.schemas.meeting_series import MeetingSeriesUpdate
from specivo.services import (
    acting_principal,
    meeting_access,
    meeting_series_access,
    meeting_series_memory,
    meeting_series_off_rule,
)
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission
from specivo.testing.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.meeting_world import join

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_WRITE = (Permission.MANAGE_MEETINGS, Permission.DELETE_MEETINGS)
_RIGHTS = [str(p) for p in (Permission.VIEW_MEETINGS, *_WRITE)]


@pytest.fixture
async def committed_series(db_engine: AsyncEngine) -> AsyncIterator[tuple[Project, User, User, Role, MeetingSeries]]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory.begin() as session:
        project = ProjectFactory.build(key="MSWR", identifier="ms-write-recheck")
        person = UserFactory.build(login="series_writer")
        role = Role(name="Series writer role", permissions=list(_RIGHTS))
        agent_role = Role(name="Series agent role", permissions=list(_RIGHTS))
        session.add_all((project, person, role, agent_role))
        await session.flush()
        agent = ServiceAccountFactory.build(login="series_writer_agent", works_for_id=person.id)
        session.add_all((agent, EnabledModule(project_id=project.id, name="meetings")))
        await session.flush()
        await join(session, person, project, role)
        await join(session, agent, project, agent_role)
        series = MeetingSeries(
            project_id=project.id,
            author_id=person.id,
            name="Weekly planning",
            title="Weekly planning",
            duration_minutes=45,
            dtstart=datetime(2026, 12, 7, 10, tzinfo=UTC),
            timezone="UTC",
            recurrence={"freq": "weekly"},
        )
        session.add(series)
    try:
        yield project, person, agent, role, series
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Project).where(Project.id == project.id))
            await session.execute(delete(User).where(User.id.in_([person.id, agent.id])))
            await session.execute(delete(Role).where(Role.id.in_([role.id, agent_role.id])))


async def _write_series(
    session: AsyncSession, project: Project, series: MeetingSeries, actor: User, permission: Permission
) -> None:
    service = MeetingSeriesService()
    if permission is Permission.DELETE_MEETINGS:
        await service.delete(session, series, actor)
    else:
        await service.update(
            session, project, series, MeetingSeriesUpdate(name="Changed name", lock_version=series.lock_version), actor
        )


@pytest.mark.parametrize("permission", _WRITE)
@pytest.mark.parametrize("loss", ["writer", "person-write", "person-view", "agent-write"])
async def test_series_write_uses_permissions_committed_while_waiting_for_its_lock(
    db_engine: AsyncEngine,
    committed_series: tuple[Project, User, User, Role, MeetingSeries],
    permission: Permission,
    loss: str,
) -> None:
    project, person, agent, role, series = committed_series
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as verifier, factory() as revoker:
        actor = await verifier.get_one(User, person.id if loss == "writer" else agent.id)
        with acting_principal.as_account(actor):
            target = await meeting_series_access.open_series(verifier, project, series.id, actor, permission)
            await revoker.get_one(MeetingSeries, series.id, with_for_update=True)
            async with _blocked_write(
                revoker, verifier, _write_series(verifier, project, target, actor, permission)
            ) as writing:
                role_id = role.id
                if loss == "agent-write":
                    role_id = await revoker.scalar(
                        select(MemberRole.role_id)
                        .join(Member)
                        .where(Member.project_id == project.id, Member.user_id == agent.id)
                    )
                revoked = Permission.VIEW_MEETINGS if loss == "person-view" else permission
                await _revoke(revoker, role_id, revoked)
                with pytest.raises(AppError) as refused:
                    await asyncio.wait_for(writing, timeout=5)

            hidden = loss == "person-view"
            assert refused.value.status_code == (404 if hidden else 403)
            if loss == "person-write":
                assert refused.value.code == acting_principal.CODE_NOT_PERMITTED
            elif not hidden:
                assert isinstance(refused.value, PermissionDeniedError)
            assert await meeting_series_access.is_visible(verifier, target, actor) is not hidden
            assert await verifier.scalar(select(MeetingSeries.name).where(MeetingSeries.id == series.id)) == series.name
            await _check_refusal_audit(
                verifier, actor, person, project.id, permission, audited=loss.startswith("person-")
            )


async def _revoke(session: AsyncSession, role_id: int | None, permission: Permission) -> None:
    assert role_id is not None
    await session.execute(
        update(Role).where(Role.id == role_id).values(permissions=[p for p in _RIGHTS if p != permission])
    )
    await session.commit()


async def _check_refusal_audit(
    session: AsyncSession, actor: User, person: User, project_id: int, permission: Permission, *, audited: bool
) -> None:
    rows = list(
        await session.scalars(
            select(SecurityAuditLog).where(
                SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
            )
        )
    )
    if not audited:
        assert rows == []
        return
    (row,) = rows
    assert (row.project_id, row.permission) == (project_id, permission)
    assert row.resource_type is None and row.resource_id is None
    assert row.details == {"on_behalf_of": person.id, "reason": acting_principal.CODE_NOT_PERMITTED, "api_key_id": None}


@asynccontextmanager
async def _blocked_write[T](
    blocker: AsyncSession, writer: AsyncSession, operation: Coroutine[object, object, T]
) -> AsyncIterator[asyncio.Task[T]]:
    pid = await writer.scalar(text("SELECT pg_backend_pid()"))
    writing = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(5):
            while not await blocker.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
                assert not writing.done(), "Write finished before waiting for the lock"
                await asyncio.sleep(0.01)
        yield writing
    finally:
        if not writing.done():
            writing.cancel()
            with suppress(asyncio.CancelledError):
                await writing


@asynccontextmanager
async def _occurrence(
    factory: async_sessionmaker[AsyncSession], series: MeetingSeries, person: User
) -> AsyncIterator[Meeting]:
    # The next day is outside the weekly rule, but the prepared meeting still exists.
    at = series.dtstart + timedelta(days=1)
    async with factory.begin() as session:
        meeting = await add_meeting(
            session,
            project_id=series.project_id,
            author_id=person.id,
            series_id=series.id,
            occurrence_at=at,
            starts_at=at,
        )
    try:
        yield meeting
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Meeting).where(Meeting.id == meeting.id))
            await conversations.delete_conversation(session, meeting.conversation_id)


@pytest.mark.parametrize("kind", ["meeting", "series"])
@pytest.mark.parametrize("demotion", [{"is_admin": False}, {"status": "locked"}], ids=["admin-flag", "inactive"])
async def test_a_waiting_write_reloads_the_actor(
    db_engine: AsyncEngine,
    committed_series: tuple[Project, User, User, Role, MeetingSeries],
    kind: str,
    demotion: dict[str, object],
) -> None:
    project, person, _, role, series = committed_series
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory.begin() as setup:
        await setup.execute(update(User).where(User.id == person.id).values(is_admin=True))
        await setup.execute(update(Role).where(Role.id == role.id).values(permissions=[str(Permission.VIEW_MEETINGS)]))

    permission = Permission.MANAGE_MEETINGS
    async with _occurrence(factory, series, person) as meeting, factory() as writer, factory() as blocker:
        actor = await writer.get_one(User, person.id)
        assert actor.is_admin
        await meeting_access.require_access(writer, actor, project, permission)
        if kind == "meeting":
            target = await writer.get_one(Meeting, meeting.id)
            await blocker.get_one(Meeting, meeting.id, with_for_update=True)
            data = MeetingUpdate(title="Changed title", lock_version=target.lock_version)
            operation = MeetingService().update(writer, target, data, actor)
        else:
            row = await writer.get_one(MeetingSeries, series.id)
            await blocker.get_one(MeetingSeries, series.id, with_for_update=True)
            operation = _write_series(writer, project, row, actor, permission)
        async with _blocked_write(blocker, writer, operation) as writing:
            await blocker.execute(update(User).where(User.id == person.id).values(**demotion))
            await blocker.commit()
            with pytest.raises(AppError) as refused:
                await asyncio.wait_for(writing, timeout=5)
        assert refused.value.status_code == (404 if "status" in demotion else 403)


async def test_a_waiting_cancellation_refuses_a_meeting_marked_held(
    db_engine: AsyncEngine, committed_series: tuple[Project, User, User, Role, MeetingSeries]
) -> None:
    project, person, _, _, series = committed_series
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with _occurrence(factory, series, person) as meeting, factory() as writer, factory() as blocker:
        actor = await writer.get_one(User, person.id)
        row = await writer.get_one(MeetingSeries, series.id)
        await blocker.get_one(Meeting, meeting.id, with_for_update=True)
        assert meeting.occurrence_at is not None
        operation = MeetingSeriesService().materialise(writer, project, row, meeting.occurrence_at, actor, cancel=True)
        async with _blocked_write(blocker, writer, operation) as writing:
            await blocker.execute(update(Meeting).where(Meeting.id == meeting.id).values(status="held"))
            await blocker.commit()
            with pytest.raises(AppError) as refused:
                await asyncio.wait_for(writing, timeout=5)
        assert (refused.value.status_code, refused.value.code) == (422, "occurrence_held")
        assert await writer.scalar(select(Meeting.status).where(Meeting.id == meeting.id)) == "held"


@pytest.mark.parametrize("action", ["prepare", "cancel", "forget", "delete-off-rule"])
async def test_occurrence_and_speaker_writes_recheck_permissions_under_the_series_lock(
    db_engine: AsyncEngine,
    committed_series: tuple[Project, User, User, Role, MeetingSeries],
    action: str,
) -> None:
    project, person, _, role, series = committed_series
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory.begin() as setup:
        memory = MeetingSeriesSpeaker(series_id=series.id, user_id=person.id, label_normalized="speaker")
        setup.add(memory)
    permission = Permission.DELETE_MEETINGS if action == "delete-off-rule" else Permission.MANAGE_MEETINGS
    async with _occurrence(factory, series, person) as meeting, factory() as writer, factory() as blocker:
        actor = await writer.get_one(User, person.id)
        row = await meeting_series_access.open_series(writer, project, series.id, actor, permission)
        await blocker.get_one(MeetingSeries, series.id, with_for_update=True)
        actions = {
            "prepare": lambda: MeetingSeriesService().materialise(writer, project, row, series.dtstart, actor),
            "cancel": lambda: MeetingSeriesService().materialise(
                writer, project, row, meeting.starts_at, actor, cancel=True
            ),
            "forget": lambda: meeting_series_memory.forget(writer, row, memory.id, actor),
            "delete-off-rule": lambda: _delete_off_rule(writer, row, meeting, actor),
        }
        async with _blocked_write(blocker, writer, actions[action]()) as writing:
            await _revoke(blocker, role.id, permission)
            with pytest.raises(PermissionDeniedError) as refused:
                await asyncio.wait_for(writing, timeout=5)
        assert refused.value.status_code == 403
        assert await writer.scalar(select(Meeting.status).where(Meeting.id == meeting.id)) == "scheduled"
        assert (
            await writer.scalar(select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.id == memory.id))
            == memory.id
        )
        assert list(await writer.scalars(select(Meeting.id).where(Meeting.series_id == series.id))) == [meeting.id]


async def _delete_off_rule(session: AsyncSession, series: MeetingSeries, meeting: Meeting, actor: User) -> None:
    row = await session.get_one(Meeting, meeting.id)
    await meeting_series_off_rule.delete_off_rule(session, series, row, actor, series.dtstart)
