"""Chats: the thread of a passage, an index for reading by time, and the client column of a conversation.

Create Date: 2026-12-27
Revision ID: 0237
Revises: 0236

Touches only schema ``conv``:

- ``conv.passages.thread_id``: the thread (``conv.threads``) a chat message
  belongs to; ``ON DELETE SET NULL``, with a partial index for that. NULL for
  every passage of a meeting.
- ``ix_passages_conversation_occurred`` on ``(conversation_id, occurred_at,
  number)``: a chat is read in the order of its messages' times.
- ``conv.conversations.client_id``: the client a conversation is held with, a
  soft reference (no foreign key crosses the schemas), with a partial index.
  Nothing writes it yet.

The partitions of ``conv.passages``, and those made later, get the column and
the indexes from their parent. The indexes build in the migration's
transaction, so writes to transcripts wait for them.

Downgrade drops the columns and the index; which thread a message was in is lost.
"""

from __future__ import annotations

from alembic import op

revision = "0237"
down_revision = "0236"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE conv.passages ADD COLUMN thread_id BIGINT")
    op.execute(
        "ALTER TABLE conv.passages ADD CONSTRAINT fk_passages_thread "
        "FOREIGN KEY (thread_id) REFERENCES conv.threads (id) ON DELETE SET NULL"
    )
    op.execute("CREATE INDEX ix_passages_thread_id ON conv.passages (thread_id) WHERE thread_id IS NOT NULL")
    op.execute("CREATE INDEX ix_passages_conversation_occurred ON conv.passages (conversation_id, occurred_at, number)")
    op.execute("ALTER TABLE conv.conversations ADD COLUMN client_id INTEGER")
    op.execute("CREATE INDEX ix_conversations_client_id ON conv.conversations (client_id) WHERE client_id IS NOT NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE conv.conversations DROP COLUMN client_id")
    op.execute("DROP INDEX conv.ix_passages_conversation_occurred")
    op.execute("ALTER TABLE conv.passages DROP COLUMN thread_id")
