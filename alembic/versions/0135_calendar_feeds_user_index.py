"""Index every calendar feed by its owner, revoked ones included.

Create Date: 2026-12-09
Revision ID: 0135
Revises: 0134

``ix_calendar_feeds_user_id`` (revision 0128) was partial, ``WHERE revoked_at
IS NULL``: the ``ON DELETE CASCADE`` from ``users`` could not use it, so
deleting a person scanned the whole table for their feeds. The upgrade
replaces it with an index of the same name over every row; it still serves
the owner's list of active feeds. Nothing to backfill.

The downgrade puts the partial index back.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0135"
down_revision = "0134"
branch_labels = None
depends_on = None

_INDEX = "ix_calendar_feeds_user_id"
_TABLE = "calendar_feeds"


def upgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.create_index(_INDEX, _TABLE, ["user_id"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.create_index(_INDEX, _TABLE, ["user_id"], postgresql_where=sa.text("revoked_at IS NULL"))
