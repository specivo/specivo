"""Index the journal columns that point at the user who edited or resolved an entry.

Create Date: 2026-11-28
Revision ID: 0093
Revises: 0092

``journals.edited_by_id`` and ``journals.resolved_by_id`` reference ``users``
with ``ON DELETE SET NULL`` and had no index, so deleting a user scanned the
whole journals table twice to clear them. Both are partial indexes on the
rows that hold a value: most entries are never edited or resolved, so the
indexes stay small and only the lookups that need them use them.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_journals_edited_by_id", "journals", ["edited_by_id"], postgresql_where=sa.text("edited_by_id IS NOT NULL")
    )
    op.create_index(
        "ix_journals_resolved_by_id",
        "journals",
        ["resolved_by_id"],
        postgresql_where=sa.text("resolved_by_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_journals_resolved_by_id", table_name="journals")
    op.drop_index("ix_journals_edited_by_id", table_name="journals")
