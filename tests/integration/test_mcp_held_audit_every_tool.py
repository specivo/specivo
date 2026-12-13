"""Every MCP tool call holds its throttled refusal rows back until it has answered, not only the meetings tools.

``specivo.mcp.app._get_session_and_user`` runs each call inside
``audit_hold.held_audit``: a row decided during the call (an agent refused
for its person, ``on_behalf_of_refused``; a refused key, ``auth_failure``)
is queued when the call ends and written by a worker after the answer, so
the refusal takes the same time before the answer whether a row is written
or not. Here the worker's write is paused: the row is absent while the
answer is already in, and present once the write goes on.

World: ``on_behalf_writes_world``; ``for_priya`` works for a person who
cannot reach ``home``, so its issue writes there are refused.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import audit_hold
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue
from specivo.mcp.register.lookups import specivo_whoami
from specivo.models.auth import ApiKey
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import forget_audit_throttle
from tests.integration.on_behalf_writes_world import REFUSED, World, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBH")


@asynccontextmanager
async def _writes_paused() -> AsyncIterator[asyncio.Event]:
    """Hold the worker that writes finished calls' rows until the yielded event is set."""
    await audit_hold.drain()
    await forget_audit_throttle()
    go_on = asyncio.Event()
    real = audit_hold._decide_and_write

    async def after_the_answer(*args: Any) -> None:
        await go_on.wait()
        await real(*args)

    audit_hold._decide_and_write = after_the_answer  # type: ignore[assignment]
    try:
        yield go_on
    finally:
        go_on.set()
        audit_hold._decide_and_write = real  # type: ignore[assignment]
        await audit_hold.drain()


async def _refused(key: str, tool: Callable[..., Awaitable[str]], **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(key)
    try:
        with pytest.raises(ToolError) as exc:
            await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)
    return str(exc.value)


async def _rows_now(db: AsyncSession, user_id: int, event: str) -> list[SecurityAuditLog]:
    """The rows as stored right now, without waiting for held ones."""
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.user_id == user_id, SecurityAuditLog.event_type == event)
    return list(await db.scalars(stmt))


async def test_an_issue_write_refused_for_the_agents_person_is_audited_after_the_answer(
    db_session: AsyncSession, world: World
) -> None:
    # The refused call rolls the shared session back: read what the checks need first.
    agent_id, home_id, home_key = world.user("for_priya").id, world.home.id, world.home.key
    tracker_id = world.tracker.id
    async with _writes_paused() as go_on:
        message = await _refused(
            world.keys["for_priya"], specivo_create_issue, project_key=home_key, tracker_id=tracker_id, subject="X"
        )
        assert "not found" in message
        assert await _rows_now(db_session, agent_id, "on_behalf_of_refused") == []
        go_on.set()
        await audit_hold.drain()
    rows = await _rows_now(db_session, agent_id, "on_behalf_of_refused")
    assert [(row.project_id, row.details["reason"]) for row in rows] == [(home_id, REFUSED)]


async def test_a_refused_key_on_any_tool_is_audited_after_the_answer(db_session: AsyncSession, world: World) -> None:
    key_id = await db_session.scalar(select(ApiKey.id).where(ApiKey.user_id == world.user("loner").id))
    await db_session.execute(update(ApiKey).where(ApiKey.id == key_id).values(is_active=False))
    await db_session.commit()

    def refused_key_rows() -> Any:
        return only_own_audit_rows(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "auth_failure",
                SecurityAuditLog.details["api_key_id"].as_integer() == key_id,
            )
        )

    async with _writes_paused() as go_on:
        await _refused(world.keys["loner"], specivo_whoami)
        assert list(await db_session.scalars(refused_key_rows())) == []
        go_on.set()
        await audit_hold.drain()
    [row] = list(await db_session.scalars(refused_key_rows()))
    assert row.details["source"] == "mcp" and row.details["reason"] == "api_key_inactive"
