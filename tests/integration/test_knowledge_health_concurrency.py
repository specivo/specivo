"""Two dismissals of one finding at the same time store one row.

The data is committed for real on the test's engine (two sessions must see it), so the module is
``serial`` and deletes what it made at the end.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.knowledge_health import KnowledgeFindingDismissal
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.knowledge_health_report import dismiss
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory
from tests.integration.knowledge_health_world import NOW, at

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_KEY = "KHC"


async def _seed(engine: AsyncEngine) -> tuple[int, int]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        project = ProjectFactory.build(key=_KEY, identifier="khc", name="KHC project")
        admin = AdminUserFactory.build(login="khc_admin", display_name="KHC admin", status="active")
        session.add_all([project, admin])
        await session.flush()
        session.add(EnabledModule(project_id=project.id, name="wiki"))
        wiki = Wiki(project_id=project.id)
        session.add(wiki)
        await session.flush()
        page = WikiPage(wiki_id=wiki.id, title="Lonely", slug="lonely", created_at=at("2026-11-01"))
        session.add(page)
        await session.flush()
        session.add(WikiContent(page_id=page.id, author_id=admin.id, text="Notes.", version=1))
        await session.commit()
        return project.id, admin.id


async def _cleanup(engine: AsyncEngine) -> None:
    async with AsyncSession(engine) as session:
        await session.execute(delete(Project).where(Project.key == _KEY))
        admin_id = await session.scalar(select(User.id).where(User.login == "khc_admin"))
        if admin_id is not None:
            await session.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin_id))
            await session.execute(delete(User).where(User.id == admin_id))
        await session.commit()


async def _dismiss(engine: AsyncEngine, project_id: int, admin_id: int, reason: str) -> int:
    async with AsyncSession(engine) as session:
        project = await session.get(Project, project_id)
        admin = await session.get(User, admin_id)
        assert project is not None and admin is not None
        row, _finding = await dismiss(session, admin, project, "orphan_page", f"wiki:{_KEY}/lonely", reason, now=NOW)
        dismissal_id = row.id
        await session.commit()
        return dismissal_id


async def test_two_dismissals_at_once_store_one_row(db_engine: AsyncEngine) -> None:
    await _cleanup(db_engine)
    try:
        project_id, admin_id = await _seed(db_engine)
        ids = await asyncio.gather(*(_dismiss(db_engine, project_id, admin_id, r) for r in ("first", "second")))
        assert ids[0] == ids[1]
        async with AsyncSession(db_engine) as session:
            count = await session.scalar(
                select(func.count())
                .select_from(KnowledgeFindingDismissal)
                .where(KnowledgeFindingDismissal.project_id == project_id)
            )
        assert count == 1
    finally:
        await _cleanup(db_engine)
