"""Agent work activity: the table behind the agent activity ingest (contract v1).

Create Date: 2026-11-28
Revision ID: 0096
Revises: 0095

New table ``agent_work_activities``: one row per agent thread, UTC day and
issue segment, as a reporter summarised it (``specivo.agent-activity.v1``).

- reporter columns as on ``ai_usage_entries``: ``user_id``,
  ``reporter_user_id`` (``users``, ``RESTRICT``), ``reporter_api_key_id``
  (``api_keys``, ``SET NULL``), ``idempotency_key`` (unique per ``user_id``);
- ``usage_entry_id``: the anchor usage entry (``ai_usage_entries``, ``ON
  DELETE CASCADE``, indexed). No project or issue column: both are the
  anchor's, read through it;
- ``tool_slug`` (``ai_tools.slug``), ``external_session_id``, ``thread``,
  ``thread_kind`` (``main`` / ``subagent``), ``usage_date``, ``level``
  (``counts`` / ``names`` / ``commits``), ``activity_version``;
- the ``counts`` counters as integer columns (``files_changed``,
  ``lines_added``, ``lines_removed``, ``subagents_spawned``, ``test_runs``,
  ``test_runs_failed``; all ``>= 0``, failed runs at most the runs);
- ``categories``, ``timeline`` and ``details`` (``JSONB``);
- ``revision`` and timestamps.

A new, empty table: nothing existing is touched. The downgrade drops it.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None

_TABLE = "agent_work_activities"
_COUNTERS = ("files_changed", "lines_added", "lines_removed", "subagents_spawned", "test_runs", "test_runs_failed")


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("reporter_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column(
            "reporter_api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column(
            "usage_entry_id", sa.BigInteger(), sa.ForeignKey("ai_usage_entries.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("tool_slug", sa.String(50), sa.ForeignKey("ai_tools.slug", ondelete="RESTRICT"), nullable=False),
        sa.Column("external_session_id", sa.String(200), nullable=False),
        sa.Column("thread", sa.String(64), nullable=True),
        sa.Column("thread_kind", sa.String(10), nullable=False, server_default="main"),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("level", sa.String(10), nullable=False),
        sa.Column("activity_version", sa.SmallInteger(), nullable=False),
        *(sa.Column(name, sa.Integer(), nullable=False, server_default="0") for name in _COUNTERS),
        sa.Column("categories", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("timeline", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("details", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_agent_work_activities_user_key"),
        sa.CheckConstraint("level IN ('counts', 'names', 'commits')", name="ck_agent_work_activities_level"),
        sa.CheckConstraint("thread_kind IN ('main', 'subagent')", name="ck_agent_work_activities_thread_kind"),
        sa.CheckConstraint("activity_version >= 1", name="ck_agent_work_activities_version"),
        sa.CheckConstraint("revision >= 1", name="ck_agent_work_activities_revision"),
        sa.CheckConstraint(
            " AND ".join(f"{name} >= 0" for name in _COUNTERS) + " AND test_runs_failed <= test_runs",
            name="ck_agent_work_activities_counters",
        ),
    )
    op.create_index("ix_agent_work_activities_usage_entry_id", _TABLE, ["usage_entry_id"])
    op.create_index("ix_agent_work_activities_reporter_user_id", _TABLE, ["reporter_user_id"])
    op.create_index("ix_agent_work_activities_reporter_api_key_id", _TABLE, ["reporter_api_key_id"])
    op.create_index("ix_agent_work_activities_tool_slug", _TABLE, ["tool_slug"])


def downgrade() -> None:
    op.drop_table(_TABLE)
