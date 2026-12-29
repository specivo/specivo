"""Transactional MCP audit rows and tool call counters."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_session import AgentSession
from specivo.models.security_audit import SecurityAuditLog

_deferred: ContextVar[list[SecurityAuditLog] | None] = ContextVar("deferred_tool_audit", default=None)


@contextmanager
def defer_tool_audit() -> Iterator[list[SecurityAuditLog]]:
    """Collect a read tool's transactional audit until its read session has closed."""
    rows: list[SecurityAuditLog] = []
    token = _deferred.set(rows)
    try:
        yield rows
    finally:
        _deferred.reset(token)


async def log_tool_row(session: AsyncSession, row: SecurityAuditLog) -> None:
    rows = _deferred.get()
    if rows is not None:
        rows.append(row)
    else:
        await write_tool_row(session, row)


async def write_tool_row(session: AsyncSession, row: SecurityAuditLog) -> None:
    session.add(row)
    if row.agent_session_id is not None:
        await session.execute(
            update(AgentSession)
            .where(AgentSession.id == row.agent_session_id)
            .values(tool_call_count=AgentSession.tool_call_count + 1)
            .execution_options(synchronize_session=False)
        )
    await session.flush()
