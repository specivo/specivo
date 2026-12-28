"""Meeting series writes use the permissions available after waiting for the row lock."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.models.meeting_series import MeetingSeries
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.meeting_series import MeetingSeriesUpdate
from specivo.services import acting_principal, meeting_series_access
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.permission_service import Permission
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
@pytest.mark.parametrize("as_agent", [False, True], ids=["writer", "agent"])
async def test_series_write_uses_permissions_committed_while_waiting_for_its_lock(
    db_engine: AsyncEngine,
    committed_series: tuple[Project, User, User, Role, MeetingSeries],
    monkeypatch: pytest.MonkeyPatch,
    permission: Permission,
    as_agent: bool,
) -> None:
    project, person, agent, role, series = committed_series
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    started = asyncio.Event()
    real_lock = meeting_series_access.lock_series

    async def lock(session: AsyncSession, row: MeetingSeries) -> None:
        started.set()
        await real_lock(session, row)

    monkeypatch.setattr(meeting_series_access, "lock_series", lock)
    async with factory() as verifier, factory() as revoker:
        actor = await verifier.get_one(User, agent.id if as_agent else person.id)
        with acting_principal.as_account(actor):
            target = await meeting_series_access.open_series(verifier, project, series.id, actor, permission)
            await revoker.get_one(MeetingSeries, series.id, with_for_update=True)
            writing = asyncio.create_task(_write_series(verifier, project, target, actor, permission))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                assert not writing.done()
                remaining = [right for right in _RIGHTS if right != permission]
                await revoker.execute(update(Role).where(Role.id == role.id).values(permissions=remaining))
                await revoker.commit()

                with pytest.raises(AppError) as refused:
                    await asyncio.wait_for(writing, timeout=5)
                assert refused.value.status_code == 403
                if as_agent:
                    assert refused.value.code == acting_principal.CODE_NOT_PERMITTED
                else:
                    assert isinstance(refused.value, PermissionDeniedError)
                assert await meeting_series_access.is_visible(verifier, target, actor)
                assert (
                    await verifier.scalar(select(MeetingSeries.name).where(MeetingSeries.id == series.id))
                    == series.name
                )
            finally:
                if not writing.done():
                    writing.cancel()
                    with suppress(asyncio.CancelledError):
                        await writing
