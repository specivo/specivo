"""Calendar feeds: secret-token ICS URLs a person subscribes a calendar application to.

Create Date: 2026-12-05
Revision ID: 0128
Revises: 0127

Adds ``calendar_feeds``: the owner (``ON DELETE CASCADE``), the scope (``me``
or ``project`` with its project, ``ck_calendar_feeds_scope_project``), a
name, the SHA-256 hash of the URL token (unique) and its first eight
characters, the options (JSONB), and when the feed was created, last read and
revoked. Nothing to backfill: there are no feeds before this revision.

The instance switch ``calendar_feeds_enabled`` lives in ``settings`` and
needs no row: unset means on.

The downgrade drops the table, and with it every feed URL handed out.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0128"
down_revision = "0127"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "calendar_feeds",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("token_prefix", sa.String(8), nullable=False),
        sa.Column("options", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_calendar_feeds_token_hash"),
        sa.CheckConstraint("scope IN ('me', 'project')", name="ck_calendar_feeds_scope"),
        sa.CheckConstraint("(scope = 'project') = (project_id IS NOT NULL)", name="ck_calendar_feeds_scope_project"),
    )
    op.create_index(
        "ix_calendar_feeds_user_id", "calendar_feeds", ["user_id"], postgresql_where=sa.text("revoked_at IS NULL")
    )
    op.create_index(
        "ix_calendar_feeds_project_id",
        "calendar_feeds",
        ["project_id"],
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_calendar_feeds_project_id", table_name="calendar_feeds")
    op.drop_index("ix_calendar_feeds_user_id", table_name="calendar_feeds")
    op.drop_table("calendar_feeds")
    # The instance switch goes with the feature.
    op.execute("DELETE FROM settings WHERE key = 'calendar_feeds_enabled'")
