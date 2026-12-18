"""Audit writes after an action never undo it, and the admin docs guard refuses only what it expects.

The audit insert is made to fail in PostgreSQL itself (``SELECT 1/0``): the
savepoint of ``best_effort_audit`` keeps the action's own transaction usable,
the action is saved, and one WARNING names the action without the error's text.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = pytest.mark.integration

AUDIT_LOGGER = "specivo.services.audit_best_effort"
TITLE = "Quarterly planning notes"


@pytest.fixture
def failing_insert(monkeypatch):
    from specivo.services.security_audit_service import SecurityAuditService

    async def divide_by_zero(session: AsyncSession, *, savepoint: bool = False, **_fields):
        await session.execute(text("SELECT 1/0"))

    monkeypatch.setattr(SecurityAuditService, "_persist", staticmethod(divide_by_zero))


async def _world(db: AsyncSession) -> tuple[User, Project]:
    user = UserFactory.build(login="bea_author", status="active")
    project = ProjectFactory.build(key="BEA", identifier="best-effort-audit")
    db.add_all([user, project])
    await db.commit()
    db.add(EnabledModule(project_id=project.id, name="wiki"))
    await db.commit()
    return user, project


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == AUDIT_LOGGER and r.levelno >= logging.WARNING and "write_failed" in r.getMessage()
    ]


class TestWikiAudit:
    async def test_delete_and_restore_stand_when_the_audit_insert_fails(
        self, db_session: AsyncSession, failing_insert, caplog
    ):
        svc = WikiService()
        user, project = await _world(db_session)
        page, _content = await svc.create_page(db_session, project.id, TITLE, "Agenda", user)
        await db_session.commit()

        with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            await svc.delete_page(db_session, page.id, user)
            await db_session.commit()
            deleted = await db_session.scalar(select(WikiPage.deleted_at).where(WikiPage.id == page.id))
            assert deleted is not None
            await svc.restore_page(db_session, page.id, project_id=project.id, actor=user)
            await db_session.commit()

        restored = await db_session.scalar(select(WikiPage.deleted_at).where(WikiPage.id == page.id))
        assert restored is None
        records = _warnings(caplog)
        assert [r.getMessage().split()[1] for r in records] == ["action=wiki_page_deleted", "action=wiki_page_restored"]
        assert all(f"page_id={page.id}" in r.getMessage() and "SQLSTATE 22012" in r.getMessage() for r in records)
        assert not any(TITLE in r.getMessage() for r in caplog.records)

    async def test_an_error_in_the_page_delete_itself_is_not_taken_for_an_audit_failure(
        self, db_session: AsyncSession, monkeypatch, caplog
    ):
        svc = WikiService()
        user, project = await _world(db_session)
        page, _content = await svc.create_page(db_session, project.id, TITLE, "Agenda", user)
        await db_session.commit()

        from specivo.services import wiki_service

        monkeypatch.setattr(wiki_service, "sync_sources", AsyncMock(side_effect=RuntimeError("index broke")))
        with pytest.raises(RuntimeError), caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            await svc.delete_page(db_session, page.id, user)
        assert not _warnings(caplog)


class TestAdminDocsGuard:
    async def test_an_unexpected_auth_error_is_not_read_as_not_admin(self, client: AsyncClient, monkeypatch):
        from specivo.core import security

        monkeypatch.setattr(security, "get_current_user", AsyncMock(side_effect=RuntimeError("bug")))
        try:
            resp = await client.get("/api/v1/openapi.json")
        except RuntimeError:
            return
        assert resp.status_code >= 500
