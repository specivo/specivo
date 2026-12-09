"""Two creates of the same alias at once: one succeeds, the other gets 422 ``glossary_term_taken``, not a 500.

Needs real connections, so the rows it builds are committed for real and deleted at the end
(``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.concept import ConceptTerm
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.glossary import GlossaryConceptCreate
from specivo.services.glossary_service import GlossaryService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]


async def _setup(db_engine: AsyncEngine) -> tuple[int, int]:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="GLC", identifier="glc")
        admin = AdminUserFactory.build(login="glc_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="wiki"))
        await setup.commit()
        return project.id, admin.id


async def _cleanup(db_engine: AsyncEngine, project_id: int, admin_id: int) -> None:
    async with AsyncSession(db_engine) as cleanup:
        await cleanup.execute(delete(Project).where(Project.id == project_id))
        await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin_id))
        await cleanup.execute(delete(User).where(User.id == admin_id))
        await cleanup.commit()


async def _create(db_engine: AsyncEngine, project_id: int, admin_id: int, name: str, alias: str) -> str:
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = await session.get(Project, project_id)
        actor = await session.get(User, admin_id)
        assert project is not None and actor is not None
        try:
            await GlossaryService().create(session, project, GlossaryConceptCreate(name=name, aliases=[alias]), actor)
        except AppError as exc:
            await session.rollback()
            return f"{exc.status_code} {exc.code}"
        await asyncio.sleep(0.05)  # hold the project's glossary lock while the other create waits
        await session.commit()
        return "ok"


async def test_two_creates_of_one_alias_give_one_success_and_one_422(db_engine: AsyncEngine) -> None:
    project_id, admin_id = await _setup(db_engine)
    try:
        results = await asyncio.gather(
            _create(db_engine, project_id, admin_id, "Single sign-on", "SSO"),
            _create(db_engine, project_id, admin_id, "Login portal", "ｓｓｏ"),
        )
        assert sorted(results) == ["422 glossary_term_taken", "ok"]
        async with AsyncSession(db_engine) as check:
            count = await check.scalar(
                select(func.count()).where(ConceptTerm.project_id == project_id, ConceptTerm.normalized == "sso")
            )
            assert count == 1
    finally:
        await _cleanup(db_engine, project_id, admin_id)


async def test_without_the_lock_the_unique_index_still_answers_422(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race the lock prevents, forced: the loser's insert waits on the index, then gets the 422."""

    async def no_lock(_session: AsyncSession, _project_id: int) -> None:
        return None

    monkeypatch.setattr("specivo.services.glossary_service.lock_project", no_lock)
    project_id, admin_id = await _setup(db_engine)
    try:
        results = await asyncio.gather(
            _create(db_engine, project_id, admin_id, "Single sign-on", "SSO"),
            _create(db_engine, project_id, admin_id, "Login portal", "sso"),
        )
        assert sorted(results) == ["422 glossary_term_taken", "ok"]
    finally:
        await _cleanup(db_engine, project_id, admin_id)
