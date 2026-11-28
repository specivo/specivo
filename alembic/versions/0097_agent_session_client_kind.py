"""Agent sessions: tell agent work from other API key use (``client_kind``).

Create Date: 2026-11-28
Revision ID: 0097
Revises: 0096

New column ``agent_sessions.client_kind`` (``VARCHAR(8) NOT NULL DEFAULT
'agent'``, ``CHECK (client_kind IN ('agent', 'api'))``) and the index
``ix_agent_sessions_client_kind_last_activity (client_kind, last_activity_at)``.

Existing rows are classified (:func:`classify_existing`):

- a connection-less row (no ``connection_hash``, not a webhook row) that has
  audit rows written by MCP tool calls (``details.source = 'mcp'``) held MCP
  calls of a client that sent no transport session id, mixed with the key's
  REST calls. It becomes ``client_type = 'mcp'``, ``client_kind = 'agent'``,
  and its client name and version are cleared: they named the REST client
  that opened the row, not the MCP client;
- any other REST row is ``api`` unless it carries a client session id or its
  client name starts with the slug of a known AI tool (the same list as
  ``AgentSessionService``);
- MCP and webhook rows stay ``agent`` (the default).

No audit row is rewritten. The downgrade drops the index, the constraint and
the column; the changed client type and names are not restored.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from alembic import op

revision = "0097"
down_revision = "0096"
branch_labels = None
depends_on = None

_TABLE = "agent_sessions"

#: Client names of AI tools (``_TOOL_CLIENT_PREFIXES`` plus ``hermes``), frozen at this revision.
_AGENT_CLIENT_PREFIXES = ("claude-code", "codex", "gemini-cli", "cursor", "copilot", "opencode", "hermes")


def classify_existing(conn: Connection) -> None:
    """Set ``client_kind`` (and fix the mixed MCP and REST rows) of the rows that exist."""
    conn.execute(
        sa.text(
            """
            UPDATE agent_sessions s
               SET client_type = 'mcp', client_kind = 'agent', client_name = NULL, client_version = NULL
             WHERE s.connection_hash IS NULL
               AND s.client_type = 'rest'
               AND EXISTS (
                   SELECT 1 FROM security_audit_logs a
                    WHERE a.agent_session_id = s.id AND a.details ->> 'source' = 'mcp'
               )
            """
        )
    )
    patterns = [f"{prefix}%" for prefix in _AGENT_CLIENT_PREFIXES]
    conn.execute(
        sa.text(
            """
            UPDATE agent_sessions
               SET client_kind = 'api'
             WHERE client_type = 'rest'
               AND external_session_id IS NULL
               AND (client_name IS NULL OR NOT (lower(client_name) LIKE ANY (:patterns)))
            """
        ).bindparams(sa.bindparam("patterns", value=patterns, type_=sa.ARRAY(sa.String()))),
    )


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("client_kind", sa.String(length=8), nullable=False, server_default="agent"),
    )
    op.create_check_constraint("ck_agent_sessions_client_kind", _TABLE, "client_kind IN ('agent', 'api')")
    op.create_index("ix_agent_sessions_client_kind_last_activity", _TABLE, ["client_kind", "last_activity_at"])
    classify_existing(op.get_bind())


def downgrade() -> None:
    op.drop_index("ix_agent_sessions_client_kind_last_activity", table_name=_TABLE)
    op.drop_constraint("ck_agent_sessions_client_kind", _TABLE, type_="check")
    op.drop_column(_TABLE, "client_kind")
