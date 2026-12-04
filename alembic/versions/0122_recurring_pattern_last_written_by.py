"""Recurring patterns record who saved them last.

Create Date: 2026-12-04
Revision ID: 0122
Revises: 0121

Adds ``recurring_patterns.last_written_by_id`` (nullable, ``ON DELETE SET
NULL``) and its partial index. Create, update, split, take-over and an
occurrence override set it to the caller. When the last writer is an agent working for a person and is not
the pattern's author, the generator also checks that person before each run
(``add_issues``, and ``set_issues_private`` for a pattern whose privacy differs
from its tracker's default); a refusal skips the due occurrences with
``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``.

No backfill: existing patterns keep NULL (nobody is known to have saved them
last) and generate as before until someone saves them again.

Downgrade: drops the index and the column (its foreign key goes with it).
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0122"
down_revision = "0121"
branch_labels = None
depends_on = None

_TABLE = "recurring_patterns"
_COLUMN = "last_written_by_id"
_INDEX = "ix_recurring_patterns_last_written_by_id"


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column(_COLUMN, sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    )
    op.create_index(_INDEX, _TABLE, [_COLUMN], postgresql_where=sa.text(f"{_COLUMN} IS NOT NULL"))


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, _COLUMN)
