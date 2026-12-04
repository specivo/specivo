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
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_provider import ProjectAiProvider
from specivo.models.project import Project
from specivo.services import acting_principal
from specivo.services.concept_extraction import (
    ENABLED_BY_SETTING,
    ENABLED_SETTING,
    STATUS_DONE,
    STATUS_NO_OWNER,
    extract_project,
)
from specivo.services.permission_service import Permission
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


async def test_a_person_who_lost_the_permission_ends_the_agents_scope(db_session: AsyncSession, setup: Setup) -> None:
    """``alex``'s agent connected the repository; once ``alex`` is deactivated the subproject drops out."""
    w = setup.w
    child = await _child(db_session, setup)
    integration = await make_integration(
        db_session, w.home, scope="project_and_subprojects", created_by_id=w.user("for_alex").id
    )
    assert child.key in await scope_project_keys(db_session, integration)
    w.user("alex").status = "locked"
    await db_session.commit()
    assert child.key not in await scope_project_keys(db_session, integration)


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
