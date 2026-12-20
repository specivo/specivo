"""Workflow rules of a new issue and a move, over MCP (world: ``on_behalf_workflow_world``).

``specivo_create_issue`` judges a new issue as a transition from the
tracker's default status, with the required fields of its status, for the
agent and for its person; ``specivo_move_issue`` judges the fields a move
clears. ``for_rita`` is a ``Manager`` agent working for a ``Reporter``.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue, specivo_move_issue, specivo_update_issue
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.workflow import WorkflowTransition
from specivo.services.permission_service import clear_role_cache
from specivo.services.workflow_service import WorkflowService
from tests.factories.lookups import TrackerFactory
from tests.factories.project import ProjectFactory
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_workflow_world import (
    REFUSED,
    WorkflowWorld,
    build_workflow_world,
    refusals,
    stored_seed,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> WorkflowWorld:
    return await build_workflow_world(db_session, "MWE")


@pytest.fixture
async def target(db_session: AsyncSession, world: WorkflowWorld) -> Project:
    db = db_session
    project = ProjectFactory.build(key="MWET", identifier="mwe-target", is_public=False)
    role = Role(name="MWE Target Adder", permissions=["view_issues", "add_issues", "edit_issues"], builtin=0)
    db.add_all([project, role])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    for name in ("rita", "mona", "for_rita", "for_mona", "low_for_rita"):
        member = Member(user_id=world.user(name).id, project_id=project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return project


async def _as(w: WorkflowWorld, who: str, tool: Any, **arguments: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        result: str = await tool(**arguments)
        return result
    finally:
        mcp_raw_key_var.reset(token)


# A refused tool call rolls the shared session back and expires the world's rows: tests read plain ids first.


async def _count(db: AsyncSession, project_id: int) -> int:
    return int(await db.scalar(select(func.count()).select_from(Issue).where(Issue.project_id == project_id)) or 0)


async def _create(w: WorkflowWorld, who: str, where: tuple[str, int], **fields: Any) -> str:
    project_key, tracker_id = where
    return await _as(
        w, who, specivo_create_issue, project_key=project_key, tracker_id=tracker_id, subject="Work", **fields
    )


async def test_create_in_a_status_the_agents_person_may_not_reach_is_a_tool_error(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    closed_id, agent_id, project_id = w.closed.id, w.user("for_rita").id, w.project.id
    where = (w.project.key, w.tracker.id)
    before = await _count(db_session, project_id)
    with pytest.raises(ToolError) as exc:
        await _create(w, "for_rita", where, status_id=closed_id, estimated_hours=2)
    assert "may not make this change" in str(exc.value), str(exc.value)
    assert await _count(db_session, project_id) == before
    rows = await refusals(db_session, agent_id)
    assert rows and {r.details["reason"] for r in rows} == {REFUSED}


async def test_the_agents_own_workflow_refuses_first(db_session: AsyncSession, world: WorkflowWorld) -> None:
    w = world
    where, closed_id = (w.project.key, w.tracker.id), w.closed.id
    with pytest.raises(ToolError) as exc:
        await _create(w, "low_for_rita", where, status_id=closed_id, estimated_hours=2)
    assert "not allowed" in str(exc.value), str(exc.value)
    with pytest.raises(ToolError) as required:
        await _create(w, "low_for_rita", where)
    assert "estimated_hours" in str(required.value), str(required.value)


@pytest.mark.parametrize("who", ["for_mona", "loner"])
async def test_create_in_a_status_the_person_may_reach(world: WorkflowWorld, who: str) -> None:
    w = world
    out = await _create(w, who, (w.project.key, w.tracker.id), status_id=w.closed.id, estimated_hours=2)
    assert "Created issue" in out, out


async def test_a_move_that_clears_the_persons_read_only_version_is_a_tool_error(
    db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    project_id, target_key = w.project.id, target.key
    with pytest.raises(ToolError) as exc:
        await _as(w, "for_rita", specivo_move_issue, issue_ref=w.seed_key, target_project_key=target_key)
    assert "may not make this change" in str(exc.value), str(exc.value)
    assert (await stored_seed(db_session, w)).project_id == project_id


async def test_a_move_the_agents_own_rules_forbid_is_a_tool_error(
    db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    with pytest.raises(ToolError) as exc:
        await _as(w, "low_for_rita", specivo_move_issue, issue_ref=w.seed_key, target_project_key=target.key)
    assert "read-only" in str(exc.value), str(exc.value)


async def test_a_move_the_person_may_make(db_session: AsyncSession, world: WorkflowWorld, target: Project) -> None:
    w = world
    target_id = target.id
    out = await _as(w, "for_mona", specivo_move_issue, issue_ref=w.seed_key, target_project_key=target.key)
    assert "MWET-" in out, out
    seed = await stored_seed(db_session, w)
    assert (seed.project_id, seed.fixed_version_id) == (target_id, None)


async def test_tracker_edit_requires_the_status_for_the_agent_and_its_person(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    destination = TrackerFactory.build(name="MCP destination", default_status_id=w.open.id)
    db_session.add(destination)
    await db_session.flush()
    [manager] = await WorkflowService().role_ids(db_session, w.user("mona"), w.project.id)
    db_session.add(
        WorkflowTransition(
            tracker_id=destination.id, role_id=manager, old_status_id=w.closed.id, new_status_id=w.open.id
        )
    )
    key, tracker_id, agent_id = w.seed_key, destination.id, w.user("for_rita").id
    original_tracker = w.tracker.id
    await db_session.commit()

    with pytest.raises(ToolError, match="may not make this change"):
        await _as(w, "for_rita", specivo_update_issue, issue_ref=key, tracker_id=tracker_id)
    assert (await stored_seed(db_session, w)).tracker_id == original_tracker
    rows = await refusals(db_session, agent_id)
    assert rows and {r.permission for r in rows} == {"edit_issues"}

    result = await _as(w, "for_mona", specivo_update_issue, issue_ref=key, tracker_id=tracker_id)
    assert result.startswith(f"Updated issue {key}")
    assert (await stored_seed(db_session, w)).tracker_id == tracker_id
