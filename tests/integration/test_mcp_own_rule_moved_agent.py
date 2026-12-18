"""Over MCP, an agent moved to another person stops seeing the previous person's issues by authorship.

The MCP twin of the reading part of ``test_own_rule_agent_authorship``
(world: ``own_visibility_agent_world``, plus ``own_agent``, a service account
with the ``Own`` role working for ``omar``). Moved to ``nina``, the agent
no longer finds omar's issue in the issue list, on the issue page or in
search, nor an issue assigned to it that nina cannot see; omar keeps his. The guarded
writes (thread resolve, files) have no MCP tool.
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
from specivo.mcp.register.issues import specivo_create_issue, specivo_list_issues, specivo_show_issue
from specivo.mcp.register.search import specivo_search
from specivo.models.issue import Issue
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.own_visibility_agent_world import World, add_key, build_world, join

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OWM")
    account = ServiceAccountFactory.build(login="owm_own_agent", status="active", works_for_id=w.user("omar").id)
    db_session.add(account)
    await db_session.flush()
    await join(db_session, account, w.project, w.roles["Own"])
    w.users["own_agent"] = account
    await add_key(db_session, w, "own_agent")
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _create(db: AsyncSession, w: World, subject: str, **fields: Any) -> str:
    """own_agent's new issue for omar: its display key."""
    out = await _call(
        w,
        "own_agent",
        specivo_create_issue,
        project_key=w.project.key,
        tracker_id=w.tracker.id,
        subject=subject,
        **fields,
    )
    match = re.search(rf"\b({w.project.key}-\d+)\b", out)
    assert match, out
    issue = await db.scalar(select(Issue).where(Issue.project_key == w.project.key, Issue.subject == subject))
    assert issue is not None and issue.on_behalf_of_id == w.user("omar").id
    return match.group(1)


async def _move(db: AsyncSession, w: World, to: str) -> None:
    w.user("own_agent").works_for_id = w.user(to).id
    await db.commit()
    clear_role_cache(db)


async def _reload(db: AsyncSession, w: World) -> None:
    """A failed call rolled the shared session back: load the world's rows again."""
    for row in (w.project, w.tracker, w.open, w.done, *w.users.values()):
        await db.refresh(row)


async def _sees(db: AsyncSession, w: World, who: str, key: str, word: str) -> list[bool]:
    """Whether *who* finds *key* in the issue list, on its page and in search for *word*."""
    listed = await _call(w, who, specivo_list_issues, project_key=w.project.key, status="all")
    found = await _call(w, who, specivo_search, query=word, project_key=w.project.key, scope="issues", mode="keyword")
    try:
        await _call(w, who, specivo_show_issue, issue_ref=key)
        shown = True
    except ToolError:
        await _reload(db, w)
        shown = False
    return [key in listed, shown, key in found]


async def test_a_moved_agent_stops_seeing_the_previous_persons_issue(db_session: AsyncSession, world: World) -> None:
    w = world
    key = await _create(db_session, w, "Warehouse lease renewal", is_private=True)
    assert await _sees(db_session, w, "own_agent", key, "warehouse") == [True, True, True]

    await _move(db_session, w, "nina")
    assert await _sees(db_session, w, "own_agent", key, "warehouse") == [False, False, False]
    assert await _sees(db_session, w, "omar", key, "warehouse") == [True, True, True]


async def test_a_moved_agent_no_longer_sees_an_issue_assigned_to_it_that_its_person_cannot(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    key = await _create(db_session, w, "Freight invoice audit", assigned_to_id=w.user("own_agent").id)
    await _move(db_session, w, "nina")
    assert await _sees(db_session, w, "own_agent", key, "freight") == [False, False, False]
