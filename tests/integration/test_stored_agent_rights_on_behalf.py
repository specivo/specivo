"""Work done later as a stored agent: a scheduled concept extraction run, a repository's subproject scope.

World: ``on_behalf_setup_world``; every agent holds ``manage_project`` in
``home``. An agent that switched concept extraction on, or connected a
repository, keeps those rights only while the person it works for holds
them too (``acting_principal.account_holds``): an agent of ``priya`` (no
access) or ``dana`` (a reader) pays for no run and brings no subproject into
the scope; an agent of ``alex`` and an autonomous one do. So does an
administrator agent only while its person is an administrator.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_provider import ProjectAiProvider
from specivo.models.member import Member
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.services import acting_principal
from specivo.services.concept_extraction import (
    ENABLED_BY_SETTING,
    ENABLED_SETTING,
    STATUS_DONE,
    STATUS_NO_OWNER,
    extract_project,
)
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.services.repository_hooks import scope_project_keys
from tests.factories.project import ProjectFactory
from tests.fixtures.forge_hooks import make_integration
from tests.integration.concept_helpers import FakeModel
from tests.integration.on_behalf_setup_world import (
    ADMIN_ALLOWED,
    ADMIN_BARRED,
    ALLOWED,
    BARRED,
    Setup,
    build_setup_world,
)
from tests.integration.on_behalf_writes_world import grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    return await build_setup_world(db_session, "SAR")


async def _child(db: AsyncSession, s: Setup) -> Project:
    """A subproject of ``home`` every agent and ``alex`` manage."""
    home = s.w.home
    path = f"{home.path}.sar_child"
    child: Project = ProjectFactory.build(key="SARC", identifier="sar-child", parent_id=home.id, path=path)
    db.add(child)
    await db.flush()
    s.w.projects["child"] = child
    for who in ("alex", "for_alex", "for_priya", "for_dana", "loner", ADMIN_BARRED, ADMIN_ALLOWED):
        await grant(db, s.w, who, "child", ["view_issues", "manage_project"])
    return child


@pytest.mark.parametrize("who", BARRED)
async def test_a_subproject_is_left_out_when_the_agents_person_may_not_manage_it(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    w = setup.w
    child = await _child(db_session, setup)
    integration = await make_integration(
        db_session, w.home, scope="project_and_subprojects", created_by_id=w.user(who).id
    )
    assert await scope_project_keys(db_session, integration) == {w.home.key: w.home.id}
    assert child.key not in await scope_project_keys(db_session, integration)


@pytest.mark.parametrize("who", [*ALLOWED, "alex", ADMIN_ALLOWED])
async def test_a_subproject_counts_when_the_agents_person_manages_it(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    w = setup.w
    child = await _child(db_session, setup)
    integration = await make_integration(
        db_session, w.home, scope="project_and_subprojects", created_by_id=w.user(who).id
    )
    assert await scope_project_keys(db_session, integration) == {w.home.key: w.home.id, child.key: child.id}


async def test_an_administrator_agent_counts_only_with_an_administrator_person(
    db_session: AsyncSession, setup: Setup
) -> None:
    """``admin_for_dana`` holds no admin rights; with roles of its own its person still decides."""
    w = setup.w
    await _child(db_session, setup)
    barred = w.user(ADMIN_BARRED)
    assert not await acting_principal.account_holds(db_session, barred, Permission.MANAGE_PROJECT, w.away.id)
    assert not await acting_principal.account_holds(
        db_session, barred, Permission.MANAGE_PROJECT, w.projects["child"].id
    )
    allowed = w.user(ADMIN_ALLOWED)
    assert await acting_principal.account_holds(db_session, allowed, Permission.MANAGE_PROJECT, w.away.id)


async def _scope_of(db: AsyncSession, s: Setup, who: str) -> set[str]:
    """The project keys of the repository *who* connected to ``home`` (made on the first call of a test)."""
    integration = await db.scalar(
        select(RepositoryIntegration).where(RepositoryIntegration.created_by_id == s.w.user(who).id)
    )
    if integration is None:
        integration = await make_integration(
            db, s.w.home, repo=f"example-org/{who}", scope="project_and_subprojects", created_by_id=s.w.user(who).id
        )
    return set(await scope_project_keys(db, integration))


async def test_a_person_no_longer_active_ends_the_agents_scope(db_session: AsyncSession, setup: Setup) -> None:
    """Once ``alex`` (or the agent itself) is locked, the subproject drops out of his agent's repository."""
    w = setup.w
    child = await _child(db_session, setup)
    assert child.key in await _scope_of(db_session, setup, "for_alex")
    w.user("alex").status = "locked"
    await db_session.commit()
    assert child.key not in await _scope_of(db_session, setup, "for_alex")
    # A locked agent brings in no subproject either, whoever it works for.
    assert child.key in await _scope_of(db_session, setup, "loner")
    w.user("loner").status = "locked"
    await db_session.commit()
    assert await _scope_of(db_session, setup, "loner") == {w.home.key}


async def test_a_person_who_lost_the_permission_ends_the_agents_scope(db_session: AsyncSession, setup: Setup) -> None:
    """``alex`` loses ``manage_project`` in the subproject: his agent's repository no longer reaches it."""
    w = setup.w
    child = await _child(db_session, setup)
    assert child.key in await _scope_of(db_session, setup, "for_alex")
    await db_session.execute(delete(Member).where(Member.user_id == w.user("alex").id, Member.project_id == child.id))
    await db_session.commit()
    clear_role_cache(db_session)
    assert child.key not in await _scope_of(db_session, setup, "for_alex")


async def test_an_agent_without_the_permission_itself_gets_no_subproject(
    db_session: AsyncSession, setup: Setup
) -> None:
    """``alex`` manages the subproject, his agent does not: its own roles still count."""
    w = setup.w
    child = await _child(db_session, setup)
    stmt = delete(Member).where(Member.user_id == w.user("for_alex").id, Member.project_id == child.id)
    await db_session.execute(stmt)
    await db_session.commit()
    clear_role_cache(db_session)
    assert await _scope_of(db_session, setup, "for_alex") == {w.home.key}


async def test_an_administrator_agent_loses_its_rights_when_its_person_is_demoted(
    db_session: AsyncSession, setup: Setup
) -> None:
    """``chief`` stops being an administrator: his administrator agent no longer pays for runs or widens scopes."""
    w = setup.w
    child = await _child(db_session, setup)
    stmt = delete(Member).where(Member.user_id == w.user(ADMIN_ALLOWED).id, Member.project_id == child.id)
    await db_session.execute(stmt)
    await _switched_on_by(db_session, setup, ADMIN_ALLOWED)
    assert child.key in await _scope_of(db_session, setup, ADMIN_ALLOWED)
    w.user("chief").is_admin = False
    await db_session.commit()
    clear_role_cache(db_session)
    assert await _scope_of(db_session, setup, ADMIN_ALLOWED) == {w.home.key}
    result = await extract_project(db_session, w.home.id, client=FakeModel())
    assert result.status == STATUS_NO_OWNER


# ---------------------------------------------------------------------------
# Concept extraction
# ---------------------------------------------------------------------------


async def _switched_on_by(db: AsyncSession, s: Setup, who: str) -> None:
    home = await db.get(Project, s.w.home.id)
    assert home is not None
    db.add(
        ProjectAiProvider(project_id=home.id, provider="openai", base_url="http://models.example.test/v1", model="m")
    )
    home.settings = {**(home.settings or {}), ENABLED_SETTING: True, ENABLED_BY_SETTING: s.w.user(who).id}
    await db.commit()


@pytest.mark.parametrize("who", [*BARRED, ADMIN_BARRED])
async def test_a_scheduled_run_stops_when_the_agents_person_may_not_manage_the_project(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    await _switched_on_by(db_session, setup, who)
    model = FakeModel()
    result = await extract_project(db_session, setup.w.home.id, client=model)
    assert result.status == STATUS_NO_OWNER
    assert model.sent == []
    # A manual run asked for by the same agent is refused the same way.
    result = await extract_project(db_session, setup.w.home.id, client=model, owner_id=setup.w.user(who).id)
    assert result.status == STATUS_NO_OWNER


@pytest.mark.parametrize("who", [*ALLOWED, ADMIN_ALLOWED])
async def test_a_scheduled_run_goes_on_for_an_agent_whose_person_manages_the_project(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    await _switched_on_by(db_session, setup, who)
    result = await extract_project(db_session, setup.w.home.id, client=FakeModel())
    assert result.status == STATUS_DONE
