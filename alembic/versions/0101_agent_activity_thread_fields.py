"""Agent work activity: a thread's exact active seconds, the thread that started it, and its usage by model.

Create Date: 2026-11-29
Revision ID: 0101
Revises: 0100

Three nullable columns on ``agent_work_activities`` for the optional record
properties of ``specivo.agent-activity.v1`` (``active_seconds``,
``parent_thread``, ``models``):

- ``active_seconds`` (``INTEGER NULL``, 0 to 10,000,000): the thread's
  measured active seconds in the group;
- ``parent_thread`` (``VARCHAR(64) NULL``, never equal to ``thread``): the
  thread of the subagent that started this one;
- ``thread_usage`` (``JSONB NULL``): the thread's tokens and requests by
  model, ``[{"model", "requests", "tokens": {...}}]``.

``NULL`` means the record left the property out. Existing rows keep
``NULL``.

``agent_work_sessions.main_id`` (``BIGINT NULL``, no foreign key): a
subagent row's main row. ``parent_id`` becomes the thread that started the
subagent, which may be another subagent, so the main row is kept apart. It
is filled here from ``parent_id`` (every subagent hangs under its main row
until now), so nothing needs a rebuild. The downgrade drops the columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_work_activities", sa.Column("active_seconds", sa.Integer(), nullable=True))
    op.add_column("agent_work_activities", sa.Column("parent_thread", sa.String(64), nullable=True))
    op.add_column(
        "agent_work_activities", sa.Column("thread_usage", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column("agent_work_sessions", sa.Column("main_id", sa.BigInteger(), nullable=True))
    op.execute("UPDATE agent_work_sessions SET main_id = parent_id WHERE thread_kind = 'subagent'")
    op.create_check_constraint(
        "ck_agent_work_activities_active_seconds",
        "agent_work_activities",
        "active_seconds IS NULL OR (active_seconds >= 0 AND active_seconds <= 10000000)",
    )
    op.create_check_constraint(
        "ck_agent_work_activities_parent_thread",
        "agent_work_activities",
        "parent_thread IS NULL OR thread IS NULL OR parent_thread <> thread",
    )


def downgrade() -> None:
    op.drop_constraint("ck_agent_work_activities_parent_thread", "agent_work_activities", type_="check")
    op.drop_constraint("ck_agent_work_activities_active_seconds", "agent_work_activities", type_="check")
    op.drop_column("agent_work_sessions", "main_id")
    op.drop_column("agent_work_activities", "thread_usage")
    op.drop_column("agent_work_activities", "parent_thread")
    op.drop_column("agent_work_activities", "active_seconds")
