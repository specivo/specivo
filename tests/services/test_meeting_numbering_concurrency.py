"""Two meetings created at once in one project get two numbers, 1 and 2.

Needs two real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.meeting import MeetingCreate
from specivo.services.meeting_service import MeetingService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]


async def test_concurrent_creates_get_distinct_numbers(db_engine: AsyncEngine, realtime_recorder) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="MNC", identifier="mnc")
        admin = AdminUserFactory.build(login="mnc_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="meetings"))
        await setup.commit()

    async def create(title: str) -> int:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            row = await session.get(Project, project.id)
            actor = await session.get(User, admin.id)
            assert row is not None and actor is not None
            data = MeetingCreate(title=title, starts_at=datetime(2026, 12, 3, tzinfo=UTC))
            meeting = await MeetingService().create(session, row, data, actor)
            await asyncio.sleep(0.05)  # hold the counter's row lock while the other create waits
            await session.commit()
            return meeting.number

    try:
        numbers = await asyncio.gather(create("Morning sync"), create("Afternoon sync"))
        assert sorted(numbers) == [1, 2]
        async with AsyncSession(db_engine) as check:
            stored = (await check.execute(select(Meeting.number).where(Meeting.project_id == project.id))).scalars()
            assert sorted(stored) == [1, 2]
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.commit()
