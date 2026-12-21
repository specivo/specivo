"""Store what each search returned (search impressions).

One row per signed-in search: the result refs, ranks, scores and the set-up
that ranked them, under the search id that the search's audit row carries as
its ``event_id``. No query text and no titles. A new table: nothing to backfill,
and the downgrade drops it with its rows.

Revision ID: 0171
Revises: 0170
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0171"
down_revision = "0170"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "search_impressions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("agent_session_id", sa.Integer(), nullable=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("model_id", sa.Integer(), nullable=True),
        sa.Column("model_fingerprint", sa.String(64), nullable=True),
        sa.Column("actor_kind", sa.String(8), nullable=False),
        sa.Column("channel", sa.String(8), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("filters", postgresql.ARRAY(sa.String(32)), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("page_offset", sa.Integer(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("ranking_hash", sa.String(16), nullable=False),
        sa.Column("results", postgresql.JSONB(), nullable=False),
        sa.Column("opened", postgresql.ARRAY(sa.SmallInteger()), nullable=False, server_default=sa.text("'{}'")),
        sa.CheckConstraint("actor_kind IN ('person', 'agent')", name="ck_search_impressions_actor_kind"),
        sa.CheckConstraint("channel IN ('web', 'api', 'mcp')", name="ck_search_impressions_channel"),
    )
    op.create_index("ix_search_impressions_occurred_at", "search_impressions", ["occurred_at"])
    op.create_index("ix_search_impressions_user_id", "search_impressions", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_search_impressions_user_id", table_name="search_impressions")
    op.drop_index("ix_search_impressions_occurred_at", table_name="search_impressions")
    op.drop_table("search_impressions")
