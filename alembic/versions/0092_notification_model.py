"""Notifications store structure, not text; preferences are per category.

Create Date: 2026-11-27
Revision ID: 0092
Revises: 0091

Drops ``notifications`` and ``notification_preferences`` and creates them in
the new shape. Existing rows are not converted: an old row has a rendered
title and body and no typed links, and preferences were per event type.

``notifications``: ``kind`` and ``reason``, typed foreign keys to the project
(null only for the reserved ``system`` kind), the issue (CASCADE), the latest
journal and the latest actor (both SET NULL), ``group_key``, ``event_count``
and a JSONB ``data`` document; ``read_at`` and ``done_at``; ``last_event_at``,
the inbox sort key; ``email_due_at`` and ``emailed_event_count`` for the
e-mail sweeper. Indexes: the inbox ``(user_id, last_event_at DESC, id DESC)``,
the unique partial ``(user_id, group_key) WHERE read_at IS NULL AND done_at IS
NULL`` (merge target and unread count), the partial ``(email_due_at)``, two
partial ``(last_event_at)`` indexes for retention (read or done rows, unread
rows), and one per foreign key column for cascades and filters.

``notification_preferences``: one row per ``(user_id, project_id, category)``
(``NULLS NOT DISTINCT``, so one global row per category) with ``in_app`` and
``email`` booleans.

``notification_channel_configs`` is left as it is. The downgrade restores the
0.15.0 shape, empty.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    ]


def upgrade() -> None:
    op.drop_table("notifications")
    op.drop_table("notification_preferences")

    op.create_table(
        "notifications",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=True),
        sa.Column("journal_id", sa.Integer(), sa.ForeignKey("journals.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("group_key", sa.String(80), nullable=False),
        sa.Column("event_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("data", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("email_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("emailed_event_count", sa.Integer(), nullable=False, server_default="0"),
        *_timestamps(),
        sa.CheckConstraint("project_id IS NOT NULL OR kind = 'system'", name="ck_notifications_project"),
        sa.CheckConstraint("event_count >= 1", name="ck_notifications_event_count"),
    )
    op.create_index(
        "ix_notifications_inbox", "notifications", ["user_id", sa.text("last_event_at DESC"), sa.text("id DESC")]
    )
    op.create_index(
        "uq_notifications_unread_group",
        "notifications",
        ["user_id", "group_key"],
        unique=True,
        postgresql_where=sa.text("read_at IS NULL AND done_at IS NULL"),
    )
    op.create_index(
        "ix_notifications_email_due_at",
        "notifications",
        ["email_due_at"],
        postgresql_where=sa.text("email_due_at IS NOT NULL"),
    )
    # Retention deletes read or done rows and unread rows by age, each a range scan.
    op.create_index(
        "ix_notifications_purge_settled",
        "notifications",
        ["last_event_at"],
        postgresql_where=sa.text("read_at IS NOT NULL OR done_at IS NOT NULL"),
    )
    op.create_index(
        "ix_notifications_purge_unread",
        "notifications",
        ["last_event_at"],
        postgresql_where=sa.text("read_at IS NULL AND done_at IS NULL"),
    )
    for column in ("project_id", "issue_id", "journal_id", "actor_id"):
        op.create_index(f"ix_notifications_{column}", "notifications", [column])

    op.create_table(
        "notification_preferences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("in_app", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("email", sa.Boolean(), nullable=False, server_default="true"),
        *_timestamps(),
        sa.UniqueConstraint(
            "user_id",
            "project_id",
            "category",
            name="uq_notification_preferences_user_project_category",
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint(
            "category IN ('direct', 'comments', 'changes', 'system')",
            name="ck_notification_preferences_category",
        ),
    )
    op.create_index("ix_notification_preferences_project_id", "notification_preferences", ["project_id"])


def downgrade() -> None:
    op.drop_table("notification_preferences")
    op.drop_table("notifications")

    op.create_table(
        "notification_preferences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("event_type", sa.String(50), nullable=False),
        sa.Column("channels", sa.JSON(), nullable=False, server_default="{}"),
        *_timestamps(),
        sa.UniqueConstraint("user_id", "project_id", "event_type", name="uq_notification_pref"),
    )
    op.create_index("ix_notification_preferences_user_id", "notification_preferences", ["user_id"])
    op.create_index("ix_notification_preferences_project_id", "notification_preferences", ["project_id"])

    op.create_table(
        "notifications",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_type", sa.String(50), nullable=False),
        sa.Column("entity_type", sa.String(30), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_notifications_user_id", "notifications", ["user_id"])
    op.create_index("ix_notifications_project_id", "notifications", ["project_id"])
    op.create_index("ix_notifications_inbox", "notifications", ["user_id", "is_read", sa.text("created_at DESC")])
