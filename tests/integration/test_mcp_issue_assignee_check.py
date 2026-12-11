"""Who an issue may be assigned to over MCP (world: ``issue_assignee_world``).

``specivo_create_issue`` and ``specivo_update_issue`` reach the service's
assignee check, authenticated by API key as a real client is, so an agent's
key binds the person it works for. Every refusal is a tool error with one
message, whatever the reason, and leaves nothing stored.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue, specivo_update_issue
from specivo.models.issue import Issue
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from tests.integration.issue_assignee_world import (
    MISSING_USER_ID,
    World,
    build_world,
    deactivate,
    issue_count,
    stored,
)
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MIA", keys=True)


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _refused(db: AsyncSession, w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    # The failed call rolled the shared session back.
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)
    return str(exc.value)


def _create(w: World, who: str, assignee: int) -> dict[str, Any]:
    return {"project_key": w.main.key, "tracker_id": w.tracker.id, "subject": f"By {who}", "assigned_to_id": assignee}


async def _issue(db: AsyncSession, w: World, assignee: str | None) -> tuple[int, str]:
    """A new issue's id and display key (plain values: a refused call expires the loaded rows)."""
    issue = await IssueService().create(
        db,
        w.main,
        IssueCreate(
            project_key=w.main.key,
            tracker_id=w.tracker.id,
            subject="Existing",
            assigned_to_id=w.user(assignee).id if assignee else None,
        ),
        w.user("creator"),
    )
    await db.commit()
    return issue.id, issue.display_key


async def test_create_refuses_every_unassignable_user_with_one_message(db_session: AsyncSession, world: World) -> None:
    w = world
    messages = set()
    for target in (MISSING_USER_ID, w.user("colleague").id, w.user("stranger").id, w.user("idle").id):
        messages.add(await _refused(db_session, w, "creator", specivo_create_issue, **_create(w, "creator", target)))
    assert len(messages) == 1, messages
    assert await issue_count(db_session, w.main) == 0


async def test_create_assigns_a_member_and_a_service_account(db_session: AsyncSession, world: World) -> None:
    w = world
    for target in ("mate", "bot"):
        out = await _call(w, "creator", specivo_create_issue, **_create(w, "creator", w.user(target).id))
        assert out.startswith("Created issue")
    rows = (await db_session.scalars(select(Issue.assigned_to_id).where(Issue.project_id == w.main.id))).all()
    assert sorted(rows) == sorted([w.user("mate").id, w.user("bot").id])


async def test_an_agent_whose_person_cannot_reach_the_project_may_not_create_an_assigned_issue(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    message = await _refused(db_session, w, "agent", specivo_create_issue, **_create(w, "agent", w.user("mate").id))
    # The person cannot reach ``main`` at all, so neither does the agent: "not found" before the assignee
    # check, audited as a refusal on behalf of the person.
    assert "not found" in message
    assert await issue_count(db_session, w.main) == 0
    assert await refusals(db_session, w.user("agent"))


async def test_an_agent_for_a_member_assigns_a_member(db_session: AsyncSession, world: World) -> None:
    w = world
    out = await _call(w, "helper", specivo_create_issue, **_create(w, "helper", w.user("mate").id))
    assert out.startswith("Created issue")
    rows = (await db_session.scalars(select(Issue.assigned_to_id).where(Issue.project_id == w.main.id))).all()
    assert rows == [w.user("mate").id]


async def test_an_agent_whose_person_cannot_reach_the_project_may_not_change_the_assignee(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id, ref = await _issue(db_session, w, None)
    await _refused(db_session, w, "agent", specivo_update_issue, issue_ref=ref, assigned_to_id=w.user("mate").id)
    assert (await stored(db_session, issue_id)).assigned_to_id is None


async def test_update_refuses_an_unlistable_user_and_keeps_an_inactive_one(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id, ref = await _issue(db_session, w, "mate")
    await _refused(
        db_session,
        w,
        "creator",
        specivo_update_issue,
        issue_ref=ref,
        assigned_to_id=w.user("stranger").id,
    )
    assert (await stored(db_session, issue_id)).assigned_to_id == w.user("mate").id

    await deactivate(db_session, w.user("mate"))
    out = await _call(
        w,
        "creator",
        specivo_update_issue,
        issue_ref=ref,
        subject="Renamed",
        assigned_to_id=w.user("mate").id,
    )
    assert "Updated" in out
    row = await stored(db_session, issue_id)
    assert row.subject == "Renamed"
    assert row.assigned_to_id == w.user("mate").id
