"""Issues an agent creates over MCP for a person who sees only their own issues (world: ``own_visibility_agent_world``).

The MCP twin of ``test_own_visibility_agent_issues``: the issue records the
person, the agent keeps editing, commenting, tagging and resolving it, the
person sees it in the issue list, and an agent working for another ``own``
person is refused.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.comments import specivo_add_comment
from specivo.mcp.register.issues import (
    specivo_create_issue,
    specivo_list_issues,
    specivo_show_issue,
    specivo_update_issue,
)
from specivo.mcp.register.tags import specivo_tag
from specivo.models.issue import Issue
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.own_visibility_agent_world import World, build_world, stored_issue

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OVM")


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _reload(db: AsyncSession, w: World) -> None:
    """A failed call rolled the shared session back: load the world's rows again."""
    for row in (w.project, w.tracker, w.open, w.done, *w.users.values()):
        await db.refresh(row)


async def _refused(db: AsyncSession, w: World, who: str, tool: Tool, *, hidden: bool = False, **kwargs: Any) -> None:
    """The guard refuses; or, *hidden*, the issue is missing for the agent (its person cannot see it)."""
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    await _reload(db, w)
    assert ("not found" if hidden else "may not make this change") in str(exc.value), str(exc.value)


async def _create(db: AsyncSession, w: World) -> tuple[int, str, int | None]:
    """for_omar's new issue: its id, display key and ``on_behalf_of_id`` (plain values survive a rollback)."""
    out = await _call(
        w, "for_omar", specivo_create_issue, project_key=w.project.key, tracker_id=w.tracker.id, subject="Audit"
    )
    match = re.search(rf"\b({w.project.key}-\d+)\b", out)
    assert match, out
    issue = await db.scalar(select(Issue).where(Issue.project_key == w.project.key, Issue.subject == "Audit"))
    assert issue is not None and issue.display_key == match.group(1)
    return issue.id, issue.display_key, issue.on_behalf_of_id


async def test_the_agent_works_on_the_issue_it_created_and_the_person_sees_it(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id, key, on_behalf_of_id = await _create(db_session, w)
    assert on_behalf_of_id == w.user("omar").id

    await _call(w, "for_omar", specivo_update_issue, issue_ref=key, subject="Audit Q3")
    await _call(w, "for_omar", specivo_add_comment, issue_ref=key, notes="Started")
    await _call(w, "for_omar", specivo_tag, target_ref=key, op="add", value=["finance"])
    await _call(w, "for_omar", specivo_update_issue, issue_ref=key, status_id=w.done.id, notes="Done")

    stored = await stored_issue(db_session, issue_id)
    assert (stored.subject, stored.status_id) == ("Audit Q3", w.done.id)
    assert key in await _call(w, "omar", specivo_list_issues, project_key=w.project.key, status="all")
    assert "Audit Q3" in await _call(w, "omar", specivo_show_issue, issue_ref=key)


async def test_an_agent_for_another_own_person_finds_no_issue_and_that_person_does_not_see_it(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id, key, _person = await _create(db_session, w)

    await _refused(db_session, w, "for_nina", specivo_update_issue, hidden=True, issue_ref=key, subject="Taken over")
    await _refused(db_session, w, "for_nina", specivo_add_comment, hidden=True, issue_ref=key, notes="Mine")
    await _refused(db_session, w, "for_nina", specivo_tag, hidden=True, target_ref=key, op="add", value=["x"])

    stored = await stored_issue(db_session, issue_id)
    assert stored.subject == "Audit"
    assert key not in await _call(w, "nina", specivo_list_issues, project_key=w.project.key, status="all")
    with pytest.raises(ToolError):
        await _call(w, "nina", specivo_show_issue, issue_ref=key)
