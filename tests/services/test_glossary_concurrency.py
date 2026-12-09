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


async def _session_call(db_engine: AsyncEngine, project_id: int, admin_id: int, work) -> str:
    """Run *work(session, project, actor)* in a session of its own; ``ok`` or the refusal's status and code."""
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = await session.get(Project, project_id)
        actor = await session.get(User, admin_id)
        assert project is not None and actor is not None
        try:
            await work(session, project, actor)
        except AppError as exc:
            await session.rollback()
            return f"{exc.status_code} {exc.code}"
        await asyncio.sleep(0.05)  # hold the lock while the other call waits
        await session.commit()
        return "ok"


async def _two_concepts(db_engine: AsyncEngine, project_id: int, admin_id: int) -> tuple[int, int]:
    ids = []
    for name in ("Single sign-on", "Login portal"):
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            project = await session.get(Project, project_id)
            actor = await session.get(User, admin_id)
            assert project is not None and actor is not None
            concept = await GlossaryService().create(session, project, GlossaryConceptCreate(name=name), actor)
            await session.commit()
            ids.append(concept.id)
    return ids[0], ids[1]


async def test_two_crossed_merges_give_one_merge_and_one_404(db_engine: AsyncEngine) -> None:
    from specivo.models.concept import EntityConcept
    from specivo.services import glossary_merge

    project_id, admin_id = await _setup(db_engine)
    try:
        a, b = await _two_concepts(db_engine, project_id, admin_id)

        def merging(source_id: int, into_id: int):
            async def work(session: AsyncSession, project: Project, actor: User) -> None:
                source = await session.get(EntityConcept, source_id)
                into = await session.get(EntityConcept, into_id)
                assert source is not None and into is not None
                await glossary_merge.merge(session, project, source, into, actor)

            return work

        results = await asyncio.gather(
            _session_call(db_engine, project_id, admin_id, merging(a, b)),
            _session_call(db_engine, project_id, admin_id, merging(b, a)),
        )
        assert sorted(results) == ["404 not_found", "ok"]
        async with AsyncSession(db_engine) as check:
            left = await check.scalar(select(func.count()).where(EntityConcept.project_id == project_id))
            terms = await check.scalar(select(func.count()).where(ConceptTerm.project_id == project_id))
            assert (left, terms) == (1, 2)
    finally:
        await _cleanup(db_engine, project_id, admin_id)


async def test_two_updates_adding_one_alias_without_the_lock_give_one_422(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename path (``sync_terms``): the loser's insert waits on the index, then gets the 422, not a 500."""
    from specivo.models.concept import EntityConcept
    from specivo.schemas.glossary import GlossaryConceptUpdate

    async def no_lock(_session: AsyncSession, _project_id: int) -> None:
        return None

    project_id, admin_id = await _setup(db_engine)
    try:
        a, b = await _two_concepts(db_engine, project_id, admin_id)
        monkeypatch.setattr("specivo.services.glossary_service.lock_project", no_lock)

        def adding(concept_id: int, alias: str):
            async def work(session: AsyncSession, project: Project, actor: User) -> None:
                concept = await session.get(EntityConcept, concept_id)
                assert concept is not None
                await GlossaryService().update(
                    session, project, concept, GlossaryConceptUpdate(add_aliases=[alias]), actor
                )

            return work

        results = await asyncio.gather(
            _session_call(db_engine, project_id, admin_id, adding(a, "OIDC login")),
            _session_call(db_engine, project_id, admin_id, adding(b, "oidc LOGIN")),
        )
        assert sorted(results) == ["422 glossary_term_taken", "ok"]
    finally:
        await _cleanup(db_engine, project_id, admin_id)
