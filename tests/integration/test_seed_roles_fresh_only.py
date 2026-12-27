"""The seed creates the default roles and workflow transitions once, on a fresh database, and never changes them.

The container entrypoint re-seeds on every start, so an administrator's role
edits must survive it. Serial: the test seeds rows with fixed global names
(Manager, Developer, Bug, New), which parallel modules might also create.
Everything runs inside the test's rolled-back transaction.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.cli.seed import (
    is_fresh_database,
    seed_non_member_role,
    seed_roles,
    seed_statuses,
    seed_trackers,
    seed_workflow_transitions,
)
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.role import ROLE_SYSTEM_KEY_VALUES, Role, RoleBuiltin
from specivo.models.workflow import WorkflowTransition
from specivo.services.permission_service import clear_role_cache
from specivo.services.role_service import RoleService
from specivo.services.workflow_service import WorkflowService, WorkflowWrite
from tests.integration.on_behalf_workflow_world import build_workflow_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def _role(db: AsyncSession, name: str) -> Role | None:
    return (await db.execute(select(Role).where(Role.name == name))).scalar_one_or_none()


async def _transitions(db: AsyncSession, role_id: int) -> int:
    return int(
        await db.scalar(
            select(func.count()).select_from(WorkflowTransition).where(WorkflowTransition.role_id == role_id)
        )
        or 0
    )


async def _start_fresh(db: AsyncSession) -> None:
    """Remove every custom role apart from the system ones, inside the test's transaction."""
    await db.execute(delete(Role).where(Role.builtin == RoleBuiltin.CUSTOM, Role.system_key.is_(None)))
    await db.flush()


async def test_system_roles_do_not_make_a_database_non_fresh(db_session: AsyncSession) -> None:
    """Both system roles the migrations create (Automation, Issue mirror) leave the database fresh."""
    await _start_fresh(db_session)
    system_keys = (await db_session.scalars(select(Role.system_key).where(Role.system_key.is_not(None)))).all()
    assert sorted(system_keys) == sorted(ROLE_SYSTEM_KEY_VALUES)
    assert await is_fresh_database(db_session) is True


async def test_fresh_database_gets_the_defaults(db_session: AsyncSession) -> None:
    await _start_fresh(db_session)
    await seed_statuses(db_session)
    await seed_trackers(db_session)

    assert await seed_roles(db_session) is True
    await seed_workflow_transitions(db_session, fresh=True)

    developer = await _role(db_session, "Developer")
    assert developer is not None
    assert "manage_wiki" in developer.permissions
    for name in ("Manager", "Reporter", "Agent"):
        assert await _role(db_session, name) is not None
    assert await _transitions(db_session, developer.id) == 21

    world = await build_workflow_world(db_session, "SSD")
    # Use only the seeded Developer role in this check.
    member = (
        await db_session.scalars(
            select(Member).where(Member.user_id == world.user("mona").id, Member.project_id == world.project.id)
        )
    ).one()
    await db_session.execute(delete(MemberRole).where(MemberRole.member_id == member.id))
    db_session.add(MemberRole(member_id=member.id, role_id=developer.id))
    await db_session.flush()
    clear_role_cache(db_session)
    bug = (await db_session.scalars(select(Tracker).where(Tracker.name == "Bug"))).one()
    task = (await db_session.scalars(select(Tracker).where(Tracker.name == "Task"))).one()
    new = (await db_session.scalars(select(IssueStatus).where(IssueStatus.name == "New"))).one()
    issue = Issue(project_id=world.project.id, tracker_id=bug.id, status_id=new.id)
    service = WorkflowService()
    await service.check_write(db_session, WorkflowWrite(issue, {"tracker_id": task.id}, new.id), world.user("mona"))


async def test_reseeding_never_changes_roles_or_workflows(db_session: AsyncSession) -> None:
    await _start_fresh(db_session)
    await seed_statuses(db_session)
    await seed_trackers(db_session)
    await seed_workflow_transitions(db_session, fresh=await seed_roles(db_session))

    developer = await _role(db_session, "Developer")
    reporter = await _role(db_session, "Reporter")
    agent = await _role(db_session, "Agent")
    assert developer is not None and reporter is not None and agent is not None
    developer.permissions = ["view_issues"]
    developer.issues_visibility = "own"
    reporter.name = "Reporter (renamed)"
    await db_session.delete(agent)
    removed = (
        await db_session.execute(select(WorkflowTransition).where(WorkflowTransition.role_id == developer.id).limit(1))
    ).scalar_one()
    await db_session.delete(removed)
    await db_session.commit()

    for _ in range(2):
        fresh = await seed_roles(db_session)
        assert fresh is False
        await seed_non_member_role(db_session)
        await seed_workflow_transitions(db_session, fresh=fresh)

    await db_session.refresh(developer)
    assert developer.permissions == ["view_issues"]
    assert developer.issues_visibility == "own"
    assert await _role(db_session, "Reporter") is None
    assert await _role(db_session, "Reporter (renamed)") is not None
    assert await _role(db_session, "Agent") is None
    assert await _transitions(db_session, developer.id) == 20


async def test_fresh_seed_lists_the_system_roles_after_the_defaults(db_session: AsyncSession) -> None:
    """The migrations create the system roles before the seed runs; at position 1 they must not stay first."""
    await _start_fresh(db_session)
    await db_session.execute(update(Role).where(Role.system_key.is_not(None)).values(position=1))
    await db_session.flush()

    assert await seed_roles(db_session) is True

    custom = [r for r in await RoleService().list_roles(db_session) if r.builtin == RoleBuiltin.CUSTOM]
    assert [r.name for r in custom] == [
        "Manager",
        "Developer",
        "Reporter",
        "Agent",
        "Automation",
        "Issue mirror",
        "Conversation bot",
    ]
