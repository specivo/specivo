"""An MCP tool call of an agent whose person is not active is refused, audited, and leaves nothing behind.

The MCP counterpart of the REST refusal (403 ``on_behalf_of_inactive``): every
tool call re-authenticates, and a service account working for a deactivated
person gets a tool error before the tool runs, with one audit row naming the
person. Once the person is active again the same key works.

Opens its own sessions on committed rows, like the other MCP session tests,
so it is marked ``serial``; the rows are deleted at the end.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.app import _get_session_and_user
from specivo.mcp.audit_hold import drain
from specivo.mcp.auth import mcp_raw_key_var
from specivo.models.auth import ApiKey
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine"),
]


async def _refusals(db_engine, agent_id: int) -> list[dict]:
    await drain()  # rows an MCP tool call held back are written after it answered
    async with db_engine.connect() as conn:
        rows = await conn.execute(
            select(SecurityAuditLog.details).where(
                SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == agent_id
            )
        )
        return [row[0] for row in rows]


async def test_a_tool_call_for_an_inactive_person_is_refused_and_audited(db_engine) -> None:
    async with db_engine.begin() as conn:
        session = AsyncSession(bind=conn, expire_on_commit=False)
        person = User(login="mcpinact_person", email="mcpinact-p@example.com", display_name="P", status="deactivated")
        session.add(person)
        await session.flush()
        agent = User(
            login="mcpinact_agent",
            email="mcpinact-a@example.com",
            display_name="A",
            status="active",
            is_service_account=True,
            works_for_id=person.id,
        )
        session.add(agent)
        await session.flush()
        key, raw_key = await ApiKeyService().create_key(session, agent.id, name="mcpinact")
        person_id, agent_id, key_id = person.id, agent.id, key.id
        await session.commit()

    token = mcp_raw_key_var.set(raw_key)
    try:
        ran = False
        with pytest.raises(ToolError, match="not active"):
            async with _get_session_and_user():
                ran = True
        assert ran is False
        assert await _refusals(db_engine, agent_id) == [
            {"reason": "on_behalf_of_inactive", "on_behalf_of": person_id, "api_key_id": key_id}
        ]

        async with db_engine.begin() as conn:
            await conn.execute(update(User).where(User.id == person_id).values(status="active"))
        async with _get_session_and_user() as (_session, user):
            assert user.id == agent_id
        assert len(await _refusals(db_engine, agent_id)) == 1
    finally:
        mcp_raw_key_var.reset(token)
        async with db_engine.begin() as conn:
            await conn.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == agent_id))
            await conn.execute(delete(ApiKey).where(ApiKey.id == key_id))
            await conn.execute(delete(User).where(User.id.in_([agent_id, person_id])))
        async with db_engine.connect() as conn:
            assert await conn.scalar(select(func.count()).select_from(User).where(User.id == agent_id)) == 0
