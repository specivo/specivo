"""Record how a time entry was written: its source, API key and agent session.

Create Date: 2026-11-28
Revision ID: 0094
Revises: 0093

``time_entries.source`` says how the entry was written (``manual`` in the web
UI or a cookie-session REST call, ``api`` over REST with an API key, ``mcp``
through an MCP tool, ``import`` by an importer); existing rows become
``manual``. ``api_key_id`` and ``agent_session_id`` name the key and the agent
session the entry came through and are cleared when those are deleted, so
``source`` is the durable marker. Both foreign keys get partial indexes on the
rows that hold a value: a key or session delete clears them without scanning
the table, and most entries have neither. ``api_key_id`` is a ``BIGINT``
like ``api_keys.id``.

Adding a ``NOT NULL`` column with a constant default only touches the catalog
on PostgreSQL 11 and later, so the table is not rewritten.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "time_entries",
        sa.Column("source", sa.String(8), nullable=False, server_default="manual"),
    )
    op.create_check_constraint(
        "ck_time_entries_source",
        "time_entries",
        "source IN ('manual', 'api', 'mcp', 'import')",
    )
    op.add_column("time_entries", sa.Column("api_key_id", sa.BigInteger(), nullable=True))
    op.add_column("time_entries", sa.Column("agent_session_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_time_entries_api_key_id",
        "time_entries",
        "api_keys",
        ["api_key_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_time_entries_agent_session_id",
        "time_entries",
        "agent_sessions",
        ["agent_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_time_entries_api_key_id",
        "time_entries",
        ["api_key_id"],
        postgresql_where=sa.text("api_key_id IS NOT NULL"),
    )
    op.create_index(
        "ix_time_entries_agent_session_id",
        "time_entries",
        ["agent_session_id"],
        postgresql_where=sa.text("agent_session_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_time_entries_agent_session_id", table_name="time_entries")
    op.drop_index("ix_time_entries_api_key_id", table_name="time_entries")
    op.drop_constraint("fk_time_entries_agent_session_id", "time_entries", type_="foreignkey")
    op.drop_constraint("fk_time_entries_api_key_id", "time_entries", type_="foreignkey")
    op.drop_column("time_entries", "agent_session_id")
    op.drop_column("time_entries", "api_key_id")
    op.drop_constraint("ck_time_entries_source", "time_entries", type_="check")
    op.drop_column("time_entries", "source")
