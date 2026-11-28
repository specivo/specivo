"""Agent sessions read model: the client session a main row names as its parent.

Create Date: 2026-11-28
Revision ID: 0099
Revises: 0098

Adds ``agent_work_sessions.parent_external_session_id`` (``VARCHAR(200)
NULL``): the parent client session id a main row's sources name (usage
entries' ``parent_session_id``, windows' ``parent_external_session_id``),
kept whether or not that parent has a row yet. When the parent's row is
built later, its rebuild finds the rows naming it through the new partial
index ``ix_agent_work_sessions_parent_ref (user_id,
parent_external_session_id) WHERE parent_external_session_id IS NOT NULL``
and hangs them under it.

The table is new in this release and small, so the index is built in the
migration's transaction. Nothing is rewritten: the column is filled by the
rebuilds. The downgrade drops the index and the column.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_work_sessions",
        sa.Column("parent_external_session_id", sa.String(200), nullable=True),
    )
    op.create_index(
        "ix_agent_work_sessions_parent_ref",
        "agent_work_sessions",
        ["user_id", "parent_external_session_id"],
        postgresql_where=sa.text("parent_external_session_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_agent_work_sessions_parent_ref", table_name="agent_work_sessions")
    op.drop_column("agent_work_sessions", "parent_external_session_id")
