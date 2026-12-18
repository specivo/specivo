"""Time writes over MCP by an agent acting for a person (world: ``on_behalf_time_world``).

MCP has no tool that edits or deletes a time entry; its time writes are
``specivo_log_time`` and ``specivo_timer``, which reach the "on behalf of"
guard through ``TimeEntryService.require_can_log``. Authenticated by API key
as a real client is: an agent whose person may not log time, or cannot see
the issue, gets a tool error and nothing is stored (no entry, no timer); an
agent for a person who logs time and an autonomous agent work.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.time_tracking import specivo_log_time, specivo_timer
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_time_world import World, build_world, entries_of, timer_of
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]
#: Agents whose person may not log time on ``seed``: no ``log_time``, cannot see it, outside the project.
BARRED = ("for_vic", "for_oli", "for_pat")
#: Agents whose person cannot see ``seed`` (own issues only): it is missing for them. ``pat`` is outside
#: the project: the guard refuses her agent's time before any issue is read, while a timer reads the
#: issue first, which is missing for it.
HIDDEN_FROM = frozenset({"for_oli"})
ALLOWED = ("for_leo", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBTM")


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _refused(
    db: AsyncSession, w: World, who: str, tool: Tool, *, hidden: bool | None = None, **kwargs: Any
) -> None:
    """The guard refuses; or, *hidden* (default: *who* in :data:`HIDDEN_FROM`), the issue is missing."""
    hidden = who in HIDDEN_FROM if hidden is None else hidden
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    # The failed call rolled the shared session back: load the world's rows again.
    for row in (w.project, *w.users.values()):
        await db.refresh(row)
    message = str(exc.value)
    assert ("not found" if hidden else "may not make this change") in message, message
    assert "Seed" not in message


@pytest.mark.parametrize("who", BARRED)
async def test_logging_and_starting_a_timer_are_refused_when_the_person_may_not(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    # ``pat`` cannot reach the project: it is hidden from his agent like a missing one (audited).
    out_of_reach = who == "for_pat"
    await _refused(
        db_session, w, who, specivo_log_time, hidden=who in HIDDEN_FROM or out_of_reach,
        project_key=w.project.key, hours=1.5, activity_id=w.activity_id, issue_ref=w.seed_key,
    )  # fmt: skip
    timer_hidden = who in HIDDEN_FROM or out_of_reach
    await _refused(db_session, w, who, specivo_timer, hidden=timer_hidden, op="start", issue_ref=w.seed_key)
    assert await entries_of(db_session, w.user(who)) == []
    assert await timer_of(db_session, w.user(who)) is None
    if who not in HIDDEN_FROM:
        assert await refusals(db_session, w.user(who))


@pytest.mark.parametrize("who", ALLOWED)
async def test_logging_and_the_timer_work_for_an_agent_of_a_logger_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    result = await _call(
        w, who, specivo_log_time, project_key=w.project.key, hours=1.5, activity_id=w.activity_id, issue_ref=w.seed_key
    )
    assert "Logged 1.50h" in result, result
    assert "Started a timer" in await _call(w, who, specivo_timer, op="start", issue_ref=w.seed_key)
    assert await timer_of(db_session, w.user(who)) is not None
    assert "Logged" in await _call(w, who, specivo_timer, op="stop", activity=str(w.activity_id))
    assert len(await entries_of(db_session, w.user(who))) == 2
    assert await refusals(db_session, w.user(who)) == []
