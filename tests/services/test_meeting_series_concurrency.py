"""Two calls materialising the same occurrence at once get the same meeting, and neither an error.

Needs two real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile). Each
call holds its transaction open a moment after materialising, so the other
one runs while the first meeting is not committed yet.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesSpeaker
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.meeting_series import MeetingSeriesCreate, SeriesRecurrence
from specivo.services.meeting_series_access import lock_series
from specivo.services.meeting_series_service import MeetingSeriesService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]

OCCURRENCE = datetime(2026, 12, 7, 3, 0, tzinfo=UTC)


async def test_concurrent_materialise_returns_one_meeting(db_engine: AsyncEngine, realtime_recorder) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="MSC", identifier="msc")
        admin = AdminUserFactory.build(login="msc_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="meetings"))
        data = MeetingSeriesCreate(
            name="Weekly planning",
            dtstart=datetime(2026, 12, 7, 10, 0),
            timezone="Asia/Bangkok",
            recurrence=SeriesRecurrence(freq="weekly", byday=["MO"]),
        )
        series = await MeetingSeriesService().create(setup, project, data, admin)
        await setup.commit()

    async def materialise() -> tuple[int, bool]:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            row = await session.get(Project, project.id)
            actor = await session.get(User, admin.id)
            target = await session.get(MeetingSeries, series.id)
            assert row is not None and actor is not None and target is not None
            meeting, created = await MeetingSeriesService().materialise(session, row, target, OCCURRENCE, actor)
            await asyncio.sleep(0.05)  # hold the series' row lock while the other call waits
            await session.commit()
            return meeting.id, created

    try:
        results = await asyncio.gather(materialise(), materialise())
        assert results[0][0] == results[1][0]
        assert sorted(created for _id, created in results) == [False, True]
        async with AsyncSession(db_engine) as check:
            count = await check.scalar(select(func.count(Meeting.id)).where(Meeting.series_id == series.id))
            assert count == 1
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.commit()


async def test_the_series_lock_does_not_block_rows_that_point_at_it(db_engine: AsyncEngine, realtime_recorder) -> None:
    """A writer holding the series' lock does not stop a speaker mapping from remembering a label meanwhile.

    The mapping holds its meeting's lock while it inserts the memory row, whose
    foreign key check share-locks the series; a full row lock there would let
    the two wait on each other (a deadlock with materialise or update).
    """
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="MSL", identifier="msl")
        admin = AdminUserFactory.build(login="msl_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="meetings"))
        data = MeetingSeriesCreate(
            name="Weekly planning",
            dtstart=datetime(2026, 12, 7, 10, 0),
            timezone="Asia/Bangkok",
            recurrence=SeriesRecurrence(freq="weekly", byday=["MO"]),
        )
        series = await MeetingSeriesService().create(setup, project, data, admin)
        await setup.commit()

    try:
        async with AsyncSession(db_engine, expire_on_commit=False) as holder:
            held = await holder.get(MeetingSeries, series.id)
            assert held is not None
            await lock_series(holder, held)
            async with AsyncSession(db_engine) as writer:
                await writer.execute(text("SET LOCAL lock_timeout = '2s'"))
                writer.add(MeetingSeriesSpeaker(series_id=series.id, label_normalized="team lead", user_id=admin.id))
                await writer.commit()  # would time out under a full row lock
            await holder.rollback()
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.commit()
