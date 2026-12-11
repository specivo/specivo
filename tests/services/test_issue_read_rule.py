"""``issue_read_rule``: issue reads need the module and, for an agent working for a person, the person too."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.services import acting_principal
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.workflow_service import WorkflowService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@pytest.fixture
async def world(db_session: AsyncSession) -> dict:
    db = db_session
    project = ProjectFactory.build(key="IRR", identifier="irr", is_public=False)
    person = UserFactory.build(login="irr_person", status="active")
    db.add_all([project, person])
    await db.flush()
    agent = ServiceAccountFactory.build(login="irr_agent", status="active", works_for_id=person.id)
    status = StatusFactory.build(name="IRR New", position=1)
    db.add_all([agent, status])
    await db.flush()
    tracker = TrackerFactory.build(name="IRR Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="IRR Normal", position=1)
    role = Role(name="IRR Writer", permissions=["view_issues", "edit_issues"], builtin=0)
    db.add_all([tracker, priority, role])
    await db.flush()
    for user in (person, agent):
        member = Member(user_id=user.id, project_id=project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=person.id,
    )
    db.add(issue)
    await db.commit()
    clear_role_cache(db)
    return {"project": project, "person": person, "agent": agent, "issue": issue}


def _as_agent(world: dict):
    agent, person = world["agent"], world["person"]
    return acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=person.id))


async def _visible(db: AsyncSession, user) -> list[int]:
    clause = await IssueService().visible_issues_clause(db, user)
    return list(await db.scalars(select(Issue.id).where(clause)))


async def test_an_agent_reads_what_its_active_person_reads(db_session: AsyncSession, world: dict) -> None:
    with _as_agent(world):
        assert await _visible(db_session, world["agent"]) == [world["issue"].id]
        assert await IssueService().is_visible(db_session, world["issue"], world["agent"])
        assert await WorkflowService().allowed_status_ids(db_session, world["agent"], world["issue"])


async def test_an_agent_whose_person_is_not_active_reads_nothing(db_session: AsyncSession, world: dict) -> None:
    world["person"].status = "locked"
    await db_session.commit()
    clear_role_cache(db_session)
    with _as_agent(world):
        assert await _visible(db_session, world["agent"]) == []
        assert not await IssueService().is_visible(db_session, world["issue"], world["agent"])
        assert await WorkflowService().allowed_status_ids(db_session, world["agent"], world["issue"]) == []
    # Without the principal (the agent's own view) the issue is there.
    assert await _visible(db_session, world["agent"]) == [world["issue"].id]
