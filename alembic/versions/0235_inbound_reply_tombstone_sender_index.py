"""Index reply tombstones by their sender.

Create Date: 2026-12-26
Revision ID: 0235
Revises: 0234

``inbound_reply_tombstones.sender_user_id`` references ``users`` with
``ON DELETE CASCADE``, and a tombstone is kept until its sender account is
deleted. The only index holding the column is the unique
``(handler, sender_user_id, dedupe_key)``, which does not lead with it, so
deleting a user read the whole table. The new index leads with the column.

The table is new in this release and small, so the index is built in the
migration's transaction. The downgrade drops it.
"""

from __future__ import annotations

from alembic import op

revision = "0235"
down_revision = "0234"
branch_labels = None
depends_on = None

_INDEX = "ix_inbound_reply_tombstones_sender_user_id"


def upgrade() -> None:
    op.create_index(_INDEX, "inbound_reply_tombstones", ["sender_user_id"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="inbound_reply_tombstones")
