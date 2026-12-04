"""Shared set-up of the meetings MCP tool tests: the meetings world, calls as a key, audit and passage reads.

Every tool call goes through the registered tool function (the same entry
point a client reaches) on the test's rolled-back session, authenticated by
the API key of the person named, so the key's project limit, the agent
session and the acting principal are bound as for a real client.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.mcp import app as mcp_app
from specivo.mcp.audit_hold import drain
from specivo.mcp.auth import mcp_raw_key_var
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from tests.integration.meeting_world import World

ToolFn = Callable[..., Awaitable[str]]

#: A plain transcript of two speakers, ``n`` passages, alternating.
SPEAKERS = ("Alex Kim", "Nok Sriwan")


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


async def call(world: World, who: str, tool: ToolFn, **kwargs: Any) -> str:
    """Call *tool* with the API key of *who*."""
    token = mcp_raw_key_var.set(world.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def refused(world: World, who: str, tool: ToolFn, **kwargs: Any) -> str:
    """The tool error of a call as *who* that must fail."""
    with pytest.raises(ToolError) as exc:
        await call(world, who, tool, **kwargs)
    return str(exc.value)


async def refused_fresh(db: AsyncSession, world: World, who: str, tool: ToolFn, **kwargs: Any) -> str:
    """:func:`refused`, then the world's rows read again: the failed call rolled the shared session back."""
    message = await refused(world, who, tool, **kwargs)
    for row in (world.project, world.other, *world.users.values(), *world.issues.values()):
        await db.refresh(row)
    return message


def plain_transcript(count: int, *, extra: dict[int, str] | None = None) -> str:
    """``Alex Kim: Line 1`` / ``Nok Sriwan: Line 2`` ... ; *extra* replaces the text of given positions."""
    lines = []
    for n in range(1, count + 1):
        text = (extra or {}).get(n, f"Line {n} about the release plan.")
        lines.append(f"{SPEAKERS[(n - 1) % 2]}: {text}")
    return "\n".join(lines) + "\n"


async def passage_count(db: AsyncSession, world: World, number: int) -> int:
    """The passages stored for meeting *number*, read from the table."""
    conversation_id = await db.scalar(
        select(Meeting.conversation_id).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    return int(
        await db.scalar(select(func.count()).select_from(Passage).where(Passage.conversation_id == conversation_id))
        or 0
    )


async def audit_rows(db: AsyncSession, user_id: int, event: str | None = None) -> list[SecurityAuditLog]:
    """The audit rows of *user_id* (one the test made), oldest first; rows held by a tool call included."""
    await drain()
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.user_id == user_id)
    if event is not None:
        stmt = stmt.where(SecurityAuditLog.event_type == event)
    return list((await db.execute(stmt.order_by(SecurityAuditLog.id))).scalars())


def content_lines(text: str) -> list[str]:
    """The lines between the content markers."""
    lines = text.splitlines()
    start = lines.index("<<<MEETING CONTENT")
    end = lines.index("MEETING CONTENT>>>")
    return lines[start + 1 : end]
