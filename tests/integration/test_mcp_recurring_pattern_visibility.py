"""The recurring pattern read rule over MCP (world: ``pattern_visibility_world``).

The pattern list leaves out what the caller may not see; the occurrence
list, skip, update, delete and take-over answer a hidden pattern with the error
of an unknown id and change nothing. An agent acting for a person sees only
what both may see.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.comments import specivo_list_comments
from specivo.mcp.register.recurring import (
    specivo_delete_recurring_pattern,
    specivo_list_recurrence_occurrences,
    specivo_list_recurring_patterns,
    specivo_skip_recurrence_occurrence,
    specivo_take_over_recurring_pattern,
    specivo_update_recurring_pattern,
)
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.pattern_visibility_world import World, build_world
from tests.integration.test_recurring_pattern_visibility import NAMES, SEES, UNKNOWN_ID, generated_issue

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RPM")


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _error(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    return str(exc.value)


def _per_pattern_tools(w: World) -> list[tuple[Tool, dict[str, Any]]]:
    occurrence = w.occurrence
    return [
        (specivo_list_recurrence_occurrences, {}),
        (specivo_skip_recurrence_occurrence, {"occurrence_at": occurrence}),
        (specivo_update_recurring_pattern, {"name": "Renamed"}),
        (specivo_take_over_recurring_pattern, {}),
        (specivo_delete_recurring_pattern, {}),
    ]


@pytest.mark.parametrize("who", sorted(SEES))
async def test_list_shows_only_visible_patterns(world: World, who: str) -> None:
    w = world
    text = await _call(w, who, specivo_list_recurring_patterns, project_key=w.project.key)
    for name in NAMES:
        assert (f"[{w.pid(name)}]" in text) is (name in SEES[who]), text
        if name not in SEES[who]:
            assert f"RPM {name} pattern" not in text
    assert f"({len(SEES[who])} total)" in text


@pytest.mark.parametrize("who", sorted(SEES))
async def test_pattern_tools_answer_a_hidden_pattern_like_an_unknown_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    # A failed tool call rolls the shared session back: read every value the loop needs first.
    key, ids = w.project.key, {name: w.pid(name) for name in ("secret", "shared")}
    hidden = [ids[name] for name in ids if name not in SEES[who]]
    for tool, extra in _per_pattern_tools(w):
        args = {"project_key": key, **extra}
        unknown = await _error(w, who, tool, pattern_id=UNKNOWN_ID, **args)
        assert "not found" in unknown.lower(), unknown
        for pattern_id in hidden:
            got = await _error(w, who, tool, pattern_id=pattern_id, **args)
            assert got == unknown.replace(str(UNKNOWN_ID), str(pattern_id))
    names = (await db_session.execute(select(RecurringPattern.name).order_by(RecurringPattern.id))).scalars().all()
    assert names == [f"RPM {name} pattern" for name in NAMES]
    assert await db_session.scalar(select(func.count(RecurrenceException.id))) == 0


@pytest.mark.parametrize("who", ["owner", "admin"])
async def test_owner_and_admin_read_the_private_pattern(world: World, who: str) -> None:
    w = world
    text = await _call(
        w, who, specivo_list_recurrence_occurrences, project_key=w.project.key, pattern_id=w.pid("secret")
    )
    assert "RPM secret pattern" in text


@pytest.mark.parametrize("who", ["owner", "member", "for_member"])
async def test_history_names_the_pattern_only_for_its_readers(db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    project_key = w.project.key
    key = await generated_issue(db_session, w, "secret")
    text = await _call(w, who, specivo_list_comments, issue_ref=key, include_changes=True)
    if "secret" in SEES[who]:
        assert f"created from recurring pattern {project_key} secret pattern" in text
    else:
        assert "created from a recurring pattern" in text and "secret pattern" not in text
