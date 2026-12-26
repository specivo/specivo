"""Index mirrored issues by their forge number, for search.

Create Date: 2026-12-26
Revision ID: 0234
Revises: 0233

Search finds a mirrored issue written as ``#8`` or ``GitHub #8`` by joining
``mirrored_issues.external_number`` to the number. No index led with that
column, so every search with a ``#N`` token read the whole table. The new
partial index covers the rows search can match (``issue_id IS NOT NULL``).

The table is new in this release and small, so the index is built in the
migration's transaction. The downgrade drops it.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0234"
down_revision = "0233"
branch_labels = None
depends_on = None

_INDEX = "ix_mirrored_issues_external_number"


def upgrade() -> None:
    op.create_index(
        _INDEX,
        "mirrored_issues",
        ["external_number"],
        postgresql_where=sa.text("issue_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="mirrored_issues")
