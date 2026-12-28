"""How long conversations are kept: a shorter time of their own, a legal hold, and how far back was deleted.

Create Date: 2026-12-28
Revision ID: 0259
Revises: 0261

- ``conv.conversations.conversation_retention_days``: days this chat keeps
  its messages, when shorter than the instance does; NULL follows the
  instance and the project.
- ``conv.conversations.legal_hold``: retention deletes nothing of it.
- ``conv.conversations.retention_floor``: retention has deleted everything
  before this time, and nothing older is stored again.
- An index on ``conv.message_keys`` by message, which finds the keys of
  expired messages.

The first daily run after the upgrade deletes the chats' messages past
``CONVERSATION_RETENTION_CHAT_MONTHS`` (24 months unless set). Downgrade
drops the columns with the holds they record; what retention has deleted
stays deleted, and can only be restored from a backup.
"""

from __future__ import annotations

from alembic import op

revision = "0259"
down_revision = "0261"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE conv.conversations"
        " ADD COLUMN conversation_retention_days INTEGER,"
        " ADD COLUMN legal_hold BOOLEAN NOT NULL DEFAULT false,"
        " ADD COLUMN retention_floor TIMESTAMPTZ,"
        " ADD CONSTRAINT ck_conversations_retention_days CHECK (conversation_retention_days > 0)"
    )
    op.execute("CREATE INDEX ix_message_keys_conversation_passage ON conv.message_keys (conversation_id, passage_id)")


def downgrade() -> None:
    op.execute("DROP INDEX conv.ix_message_keys_conversation_passage")
    op.execute(
        "ALTER TABLE conv.conversations"
        " DROP COLUMN retention_floor,"
        " DROP COLUMN legal_hold,"
        " DROP COLUMN conversation_retention_days"
    )
