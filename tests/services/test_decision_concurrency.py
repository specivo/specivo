"""Decisions under concurrency: two creates get numbers 1 and 2; two crossing supersedes cannot make a cycle.

Needs real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.decision import Decision
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.decision import DecisionCreate
from specivo.services import decision_relations
from specivo.services.decision_service import DecisionService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]


async def _setup(db_engine: AsyncEngine, key: str) -> tuple[int, int]:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key=key, identifier=key.lower())
        admin = AdminUserFactory.build(login=f"{key.lower()}_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="issue_tracking"))
        await setup.commit()
        return project.id, admin.id


async def _cleanup(db_engine: AsyncEngine, project_id: int, admin_id: int) -> None:
    async with AsyncSession(db_engine) as cleanup:
        await cleanup.execute(delete(Project).where(Project.id == project_id))
        await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin_id))
        await cleanup.execute(delete(User).where(User.id == admin_id))
        await cleanup.commit()


async def _create(db_engine: AsyncEngine, project_id: int, admin_id: int, title: str) -> int:
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = await session.get(Project, project_id)
        actor = await session.get(User, admin_id)
        assert project is not None and actor is not None
        decision = await DecisionService().create(session, project, DecisionCreate(title=title, statement="x"), actor)
        await asyncio.sleep(0.05)  # hold the counter's row lock while the other create waits
        await session.commit()
        return decision.number


async def test_concurrent_creates_get_distinct_numbers(db_engine: AsyncEngine) -> None:
    project_id, admin_id = await _setup(db_engine, "DNC")
    try:
        numbers = await asyncio.gather(
            _create(db_engine, project_id, admin_id, "Morning"), _create(db_engine, project_id, admin_id, "Evening")
        )
        assert sorted(numbers) == [1, 2]
        async with AsyncSession(db_engine) as check:
            stored = (await check.execute(select(Decision.number).where(Decision.project_id == project_id))).scalars()
            assert sorted(stored) == [1, 2]
    finally:
        await _cleanup(db_engine, project_id, admin_id)


async def test_crossing_supersedes_cannot_build_a_cycle(db_engine: AsyncEngine) -> None:
    project_id, admin_id = await _setup(db_engine, "DSC")
    try:
        await _create(db_engine, project_id, admin_id, "One")
        await _create(db_engine, project_id, admin_id, "Two")

        async def supersede(old: int, by: int) -> str:
            async with AsyncSession(db_engine, expire_on_commit=False) as session:
                project = await session.get(Project, project_id)
                actor = await session.get(User, admin_id)
                assert project is not None and actor is not None
                decision = await DecisionService().get(session, project, old)
                try:
                    await decision_relations.supersede(session, project, decision, by, actor)
                except AppError as exc:
                    await session.rollback()
                    return exc.code
                await asyncio.sleep(0.05)  # hold the project's supersede lock while the other one waits
                await session.commit()
                return "ok"

        results = await asyncio.gather(supersede(1, 2), supersede(2, 1))
        assert sorted(results) == ["ok", "supersede_cycle"]
        async with AsyncSession(db_engine) as check:
            rows = (await check.execute(select(Decision.status).where(Decision.project_id == project_id))).scalars()
            assert sorted(rows) == ["accepted", "superseded"]
    finally:
        await _cleanup(db_engine, project_id, admin_id)
