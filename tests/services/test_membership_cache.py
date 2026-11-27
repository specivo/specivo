"""Changing a membership in a session clears that session's cached memberships and issue visibility filter.

Memberships and the visibility filter built from them are cached per session
(``permission_service``). The services that change who belongs where clear
that cache, so the same session sees the change at once.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.issue import Issue
from specivo.models.role import Role
from specivo.services.issue_service import IssueService
from specivo.services.project_service import Principal, ProjectService
from specivo.services.user_group_service import UserGroupService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_projects = ProjectService()
_issues = IssueService()
_groups = UserGroupService()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> dict:
    """A private project with one issue, a role granting view_issues, and a user who is not a member yet."""
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    project = ProjectFactory.build(key="MCACHE", identifier="mcache", is_public=False)
    user = UserFactory.build(login="mcache_user", status="active")
    author = UserFactory.build(login="mcache_author", status="active")
    role = Role(name="mcache-viewer", permissions=["view_issues"], builtin=0, issues_visibility="all")
    db_session.add_all([tracker, status, priority, project, user, author, role])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=author.id,
    )
    db_session.add(issue)
    await db_session.commit()
    return {"project": project, "user": user, "role": role, "issue": issue}


async def _sees(db: AsyncSession, w: dict) -> tuple[bool, bool]:
    """Whether the user reaches the project and sees its issue, by the cached rules."""
    try:
        await _projects.require_project_access(db, w["project"], w["user"])
        reaches = True
    except NotFoundError:
        reaches = False
    stmt = select(Issue.id).where(Issue.id == w["issue"].id)
    clause = await _issues.visible_issues_clause(db, w["user"])
    if clause is not None:
        stmt = stmt.where(clause)
    return reaches, (await db.execute(stmt)).scalar_one_or_none() is not None


async def test_adding_changing_and_removing_a_membership_applies_in_the_same_session(
    db_session: AsyncSession, world: dict
) -> None:
    principal = Principal.user(world["user"].id)
    assert await _sees(db_session, world) == (False, False)  # cached: no membership

    await _projects.add_member(db_session, world["project"], principal, [world["role"].id])
    assert await _sees(db_session, world) == (True, True)

    await _projects.update_member_roles(db_session, world["project"], principal, [])
    assert await _sees(db_session, world) == (True, False)  # a member, but no role grants view_issues

    await _projects.remove_member(db_session, world["project"], principal)
    assert await _sees(db_session, world) == (False, False)


async def test_group_membership_changes_apply_in_the_same_session(db_session: AsyncSession, world: dict) -> None:
    group = await _groups.create(db_session, "mcache-group")
    await _projects.add_member(db_session, world["project"], Principal.group(group.id), [world["role"].id])
    assert await _sees(db_session, world) == (False, False)  # cached: not in the group

    await _groups.add_user(db_session, group.id, world["user"].id)
    assert await _sees(db_session, world) == (True, True)

    await _groups.remove_user(db_session, group.id, world["user"].id)
    assert await _sees(db_session, world) == (False, False)


async def test_deleting_a_group_applies_in_the_same_session(db_session: AsyncSession, world: dict) -> None:
    group = await _groups.create(db_session, "mcache-group-del")
    await _projects.add_member(db_session, world["project"], Principal.group(group.id), [world["role"].id])
    await _groups.add_user(db_session, group.id, world["user"].id)
    assert await _sees(db_session, world) == (True, True)  # cached: a member through the group

    await _groups.delete(db_session, group.id)
    assert await _sees(db_session, world) == (False, False)
