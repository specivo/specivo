"""Agent sessions read model: which connections are shared, and step counts cut at the read limit.

Create Date: 2026-11-29
Revision ID: 0100
Revises: 0099

Adds two flags the rebuild writes when it assigns Specivo steps to threads:

- ``agent_work_session_connections.shared`` (``BOOLEAN NOT NULL DEFAULT
  false``): the window is matched to several client sessions (one
  connection, several conversations), so only its steps within the
  session's own span are the session's. The session page reads the flag the
  rebuild used instead of working it out again.
- ``agent_work_sessions.steps_truncated`` (``BOOLEAN NOT NULL DEFAULT
  false``): the session's connections hold more steps than the rebuild reads
  (the newest 5,000), so its counts are of those only.

Both tables are new in this release and small; the defaults fill existing
rows, and the next rebuild (the projection version is raised) sets them.
The downgrade drops both columns.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_work_session_connections",
        sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "agent_work_sessions",
        sa.Column("steps_truncated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("agent_work_sessions", "steps_truncated")
    op.drop_column("agent_work_session_connections", "shared")
