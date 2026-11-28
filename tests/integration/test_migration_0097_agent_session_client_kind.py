"""Migration 0097: existing agent session rows get a ``client_kind``.

A connection-less row holding MCP tool calls (audit rows with ``source = mcp``) becomes an
MCP agent row without a client name; any other REST row is an API client unless it carries
a client session id or names a known AI tool; MCP and webhook rows stay agents. Audit rows
are not rewritten. The backfill runs on the test's own connection, so it sees only the
rows the test inserted.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_session import AgentSession
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

T0 = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)


def _load_migration() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0097_agent_session_client_kind.py"
    spec = importlib.util.spec_from_file_location("migration_0097", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_existing_rows_are_classified_and_audit_rows_stay(db_session: AsyncSession) -> None:
    bot = ServiceAccountFactory.build(login="m97_bot", status="active")
    db_session.add(bot)
    await db_session.flush()
    key, _raw = await ApiKeyService().create_key(db_session, user_id=bot.id, name="m97-key")

    def row(**kw: object) -> AgentSession:
        values: dict[str, object] = {
            "api_key_id": key.id,
            "user_id": bot.id,
            "client_type": "rest",
            "started_at": T0,
            "last_activity_at": T0,
        }
        values.update(kw)
        return AgentSession(**values)

    rows = {
        "reporter": row(client_name="ai-usage-reporter", client_version="0.9.0"),
        "mixed": row(client_name="ai-usage-reporter", client_version="0.9.0"),
        "curl": row(client_name="curl", client_version="8.5"),
        "nameless": row(),
        "tool": row(client_name="Claude-Code", client_version="2.1.0"),
        "hermes": row(client_name="hermes-agent"),
        "declared": row(client_name="python-httpx", external_session_id="m97-run"),
        "mcp": row(client_type="mcp", connection_hash="a" * 64, client_name="claude-code"),
        "mixed_declared": row(client_name="curl", external_session_id="m97-mixed"),
        "webhook": row(api_key_id=None, client_type="webhook", client_name="hermes"),
    }
    db_session.add_all(rows.values())
    await db_session.flush()

    audit = [
        SecurityAuditLog(
            event_type="api_request",
            user_id=bot.id,
            agent_session_id=rows["reporter"].id,
            details={"source": "rest", "route": "/api/v1/ai-usage/ingest/"},
        ),
        SecurityAuditLog(
            event_type="api_request",
            user_id=bot.id,
            agent_session_id=rows["mixed"].id,
            details={"source": "rest", "route": "/api/v1/ai-usage/ingest/"},
        ),
        SecurityAuditLog(
            event_type="mcp_tool_call",
            user_id=bot.id,
            agent_session_id=rows["mixed"].id,
            details={"source": "mcp", "tool": "agent_session"},
        ),
        SecurityAuditLog(
            event_type="mcp_tool_call",
            user_id=bot.id,
            agent_session_id=rows["mcp"].id,
            details={"source": "mcp", "tool": "whoami"},
        ),
        SecurityAuditLog(
            event_type="mcp_tool_call",
            user_id=bot.id,
            agent_session_id=rows["mixed_declared"].id,
            details={"source": "mcp", "tool": "agent_session"},
        ),
    ]
    db_session.add_all(audit)
    await db_session.flush()
    before = {a.id: (a.agent_session_id, dict(a.details)) for a in audit}

    migration = _load_migration()
    await db_session.run_sync(lambda s: migration.classify_existing(s.connection()))
    # Running it again changes nothing.
    await db_session.run_sync(lambda s: migration.classify_existing(s.connection()))

    stmt = (
        select(AgentSession)
        .where(AgentSession.id.in_([r.id for r in rows.values()]))
        .execution_options(populate_existing=True)
    )
    got = {s.id: s for s in (await db_session.execute(stmt)).scalars().all()}
    shape = {
        name: (got[r.id].client_type, got[r.id].client_kind, got[r.id].client_name, got[r.id].client_version)
        for name, r in rows.items()
    }
    assert shape == {
        "reporter": ("rest", "api", "ai-usage-reporter", "0.9.0"),
        "mixed": ("mcp", "agent", None, None),
        "curl": ("rest", "api", "curl", "8.5"),
        "nameless": ("rest", "api", None, None),
        "tool": ("rest", "agent", "Claude-Code", "2.1.0"),
        "hermes": ("rest", "agent", "hermes-agent", None),
        "declared": ("rest", "agent", "python-httpx", None),
        "mcp": ("mcp", "agent", "claude-code", None),
        "mixed_declared": ("mcp", "agent", None, None),
        "webhook": ("webhook", "agent", "hermes", None),
    }

    audit_stmt = (
        select(SecurityAuditLog).where(SecurityAuditLog.id.in_(list(before))).execution_options(populate_existing=True)
    )
    after = {a.id: (a.agent_session_id, a.details) for a in (await db_session.execute(audit_stmt)).scalars().all()}
    assert after == before
