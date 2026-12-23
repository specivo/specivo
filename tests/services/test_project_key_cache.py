"""A session resolves a project key once (``specivo.services.project_key_cache``).

The second lookup of a key is free, in any case; the answer never outlives a
change this session makes to the project's key, its aliases or the project
itself, nor a rollback; and the API key's project limit still applies to a
cached answer.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.project import Project
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.permission_service import clear_role_cache
from specivo.services.project_service import ProjectService
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = pytest.mark.service

_svc = ProjectService()


async def _project(db: AsyncSession, key: str, identifier: str | None = None) -> Project:
    project = ProjectFactory.build(key=key, identifier=identifier or key.lower(), name=f"{key} project")
    db.add(project)
    await db.commit()
    return project


async def test_a_key_is_resolved_once_per_session(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCONCE")
    with recorded_statements(db_session) as statements:
        assert await _svc.get_by_key(db_session, "PKCONCE") is project
        assert await _svc.get_by_key(db_session, "PKCONCE") is project
        assert await _svc.get_by_key(db_session, "pkconce") is project
    assert len(statements) == 1, statements


async def test_a_missing_key_is_asked_again(db_session: AsyncSession) -> None:
    with recorded_statements(db_session) as statements:
        for _ in range(2):
            with pytest.raises(NotFoundError):
                await _svc.get_by_key(db_session, "PKCMISSING")
    assert len(statements) == 2, statements
    created = await _project(db_session, "PKCMISSING")
    assert await _svc.get_by_key(db_session, "PKCMISSING") is created


async def test_a_rename_is_followed_by_both_keys(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCOLD")
    admin = AdminUserFactory.build(login="pkc_admin", status="active")
    db_session.add(admin)
    await db_session.flush()
    assert await _svc.get_by_key(db_session, "PKCOLD") is project

    await _svc.rename(db_session, project, "PKCNEW", None, admin)
    await db_session.flush()
    assert await _svc.get_by_key(db_session, "PKCNEW") is project
    # The retired key is an alias of the same project now.
    assert await _svc.get_by_key(db_session, "PKCOLD") is project

    # A new project that takes the retired key wins over the alias, cached or not.
    taker = await _project(db_session, "PKCOLD", "pkcold-taker")
    assert await _svc.get_by_key(db_session, "PKCOLD") is taker


async def test_a_pending_key_change_bypasses_the_cache(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCPEND")
    assert await _svc.get_by_key(db_session, "PKCPEND") is project
    project.key = "PKCPEND2"  # not flushed yet: the lookup's autoflush writes it first
    with pytest.raises(NotFoundError):
        await _svc.get_by_key(db_session, "PKCPEND")
    assert await _svc.get_by_key(db_session, "PKCPEND2") is project


async def test_a_write_statement_or_a_rollback_drops_the_answers(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCSTMT")
    assert await _svc.get_by_key(db_session, "PKCSTMT") is project

    await db_session.execute(update(Project).where(Project.id == project.id).values(key="PKCSTMT2"))
    with pytest.raises(NotFoundError):
        await _svc.get_by_key(db_session, "PKCSTMT")
    await db_session.execute(text("UPDATE projects SET key = 'PKCSTMT' WHERE id = :id"), {"id": project.id})
    await db_session.refresh(project)
    assert await _svc.get_by_key(db_session, "PKCSTMT") is project

    savepoint = await db_session.begin_nested()
    await savepoint.rollback()
    with recorded_statements(db_session) as statements:
        assert (await _svc.get_by_key(db_session, "PKCSTMT")).id == project.id
    assert len(statements) == 1, statements


async def test_a_deleted_project_is_not_found(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCDEL")
    assert await _svc.get_by_key(db_session, "PKCDEL") is project
    await db_session.delete(project)
    await db_session.flush()
    with pytest.raises(NotFoundError):
        await _svc.get_by_key(db_session, "PKCDEL")


async def test_the_api_key_limit_applies_to_a_cached_answer(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCSCOPE")
    other = await _project(db_session, "PKCSCOPEB")
    assert await _svc.get_by_key(db_session, "PKCSCOPE") is project
    with bound_scope(ProjectScope(frozenset({other.id}))), pytest.raises(NotFoundError):
        await _svc.get_by_key(db_session, "PKCSCOPE")


async def test_an_expired_or_detached_project_is_read_again(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCEXP")
    assert await _svc.get_by_key(db_session, "PKCEXP") is project

    db_session.expire(project)
    with recorded_statements(db_session) as statements:
        again = await _svc.get_by_key(db_session, "PKCEXP")
    assert len(statements) == 1, statements
    assert again.key == "PKCEXP"  # loaded, no lazy load of an expired attribute

    db_session.expunge(again)
    with recorded_statements(db_session) as statements:
        fresh = await _svc.get_by_key(db_session, "PKCEXP")
    assert len(statements) == 1, statements
    assert fresh is not again
    assert fresh.key == "PKCEXP"


async def test_clearing_the_role_cache_forgets_the_keys(db_session: AsyncSession) -> None:
    project = await _project(db_session, "PKCROLE")
    assert await _svc.get_by_key(db_session, "PKCROLE") is project
    clear_role_cache(db_session)
    with recorded_statements(db_session) as statements:
        assert await _svc.get_by_key(db_session, "PKCROLE") is project
    assert len(statements) == 1, statements


async def test_the_key_lookup_brings_the_projects_modules_along(db_session: AsyncSession) -> None:
    from specivo.models.project import EnabledModule
    from specivo.services.permission_service import is_module_enabled

    project = await _project(db_session, "PKCMODS")
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    await db_session.commit()
    bare = await _project(db_session, "PKCBARE")
    clear_role_cache(db_session)  # forget any module answer the setup left
    with recorded_statements(db_session) as statements:
        assert await _svc.get_by_key(db_session, "PKCMODS") is project
        assert await _svc.get_by_key(db_session, "PKCBARE") is bare
        assert await is_module_enabled(db_session, project.id, "meetings")
        assert not await is_module_enabled(db_session, project.id, "wiki")
        assert not await is_module_enabled(db_session, bare.id, "meetings")
    assert len(statements) == 2, statements
