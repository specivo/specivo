"""Project reach over MCP is bound to an agent's person (world: ``on_behalf_writes_world``).

``for_priya`` is a member of ``home``, which its person ``priya`` cannot
reach. ``specivo_list_projects`` leaves ``home`` out, and the tools that
gate on reach alone (members, versions, sprints, tags, metadata schemas)
answer "not found" for it as for a missing project, audited as
``on_behalf_of_refused``. ``away``, which both reach, works; so does
``home`` for an agent of a member and an autonomous agent.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.lookups import specivo_list_members, specivo_list_projects
from specivo.mcp.register.metadata import specivo_list_metadata_schemas
from specivo.mcp.register.sprints import specivo_list_sprints
from specivo.mcp.register.tags import specivo_list_tags
from specivo.mcp.register.versions import specivo_list_versions
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import REFUSED, World, build_world, refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]

REACH_TOOLS: tuple[Tool, ...] = (
    specivo_list_members,
    specivo_list_versions,
    specivo_list_sprints,
    specivo_list_tags,
    specivo_list_metadata_schemas,
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MPR")


async def _call(w: World, who: str, tool: Tool, **kwargs: object) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _reload(db: AsyncSession, w: World) -> None:
    """A failed call rolls the shared session back: load the world's rows again."""
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)


async def test_list_projects_leaves_out_a_project_the_person_cannot_reach(world: World) -> None:
    w = world
    for who in ("for_alex", "loner"):
        text = await _call(w, who, specivo_list_projects, limit=100)
        assert w.home.key in text and w.away.key in text
    text = await _call(w, "for_priya", specivo_list_projects, limit=100)
    assert w.away.key in text
    assert w.home.key not in text
    assert w.home.name not in text


@pytest.mark.parametrize("tool", REACH_TOOLS, ids=lambda t: t.__name__)
async def test_reach_tools_hide_a_project_the_person_cannot_reach(
    db_session: AsyncSession, world: World, tool: Tool
) -> None:
    w = world
    with pytest.raises(ToolError) as exc:
        await _call(w, "for_priya", tool, project_key=w.home.key)
    await _reload(db_session, w)
    assert "not found" in str(exc.value).lower(), str(exc.value)
    assert w.home.name not in str(exc.value)
    rows = await refusals(db_session, w.user("for_priya"))
    assert rows and {(r.project_id, r.permission, r.details["reason"]) for r in rows} == {(w.home.id, None, REFUSED)}


@pytest.mark.parametrize("tool", REACH_TOOLS, ids=lambda t: t.__name__)
async def test_reach_tools_work_where_both_reach(world: World, tool: Tool) -> None:
    w = world
    await _call(w, "for_priya", tool, project_key=w.away.key)
    for who in ("for_alex", "loner"):
        await _call(w, who, tool, project_key=w.home.key)
