"""Reminders of client requests that wait too long.

Create Date: 2026-12-28
Revision ID: 0255
Revises: 0253

- ``conv.requests.remind_at``: when somebody is told next. An open request
  gets the time it is due; one that is overdue already is told of by the
  first run after the upgrade. Due times keep their plain hours until the
  request is answered or the project's settings change.
- ``notifications.conversation_id``: the chat a row is about (no foreign key:
  conversations are in schema ``conv``), and a row has at most one subject of
  the three.

Downgrade deletes the notifications about chats.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0255"
down_revision = "0253"
branch_labels = None
depends_on = None

_ABOUT_CHATS = sa.text("conversation_id IS NOT NULL")


def upgrade() -> None:
    op.execute("ALTER TABLE conv.requests ADD COLUMN remind_at TIMESTAMPTZ")
    op.execute("UPDATE conv.requests SET remind_at = due_at WHERE status = 'open'")
    op.execute("CREATE INDEX ix_requests_remind_at ON conv.requests (remind_at) WHERE remind_at IS NOT NULL")

    op.add_column("notifications", sa.Column("conversation_id", sa.BigInteger(), nullable=True))
    op.drop_constraint("ck_notifications_one_subject", "notifications", type_="check")
    op.create_check_constraint(
        "ck_notifications_one_subject", "notifications", "num_nonnulls(issue_id, meeting_id, conversation_id) <= 1"
    )
    op.create_index(
        "ix_notifications_conversation_id", "notifications", ["conversation_id"], postgresql_where=_ABOUT_CHATS
    )
    op.create_index(
        "ix_notifications_user_conversation",
        "notifications",
        ["user_id", "conversation_id"],
        postgresql_where=_ABOUT_CHATS,
    )


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'conversation' OR conversation_id IS NOT NULL")
    op.drop_index("ix_notifications_user_conversation", table_name="notifications")
    op.drop_index("ix_notifications_conversation_id", table_name="notifications")
    op.drop_constraint("ck_notifications_one_subject", "notifications", type_="check")
    op.drop_column("notifications", "conversation_id")
    op.create_check_constraint(
        "ck_notifications_one_subject", "notifications", "meeting_id IS NULL OR issue_id IS NULL"
    )
    op.execute("ALTER TABLE conv.requests DROP COLUMN remind_at")
