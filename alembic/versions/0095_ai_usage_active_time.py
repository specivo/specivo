"""AI usage entries store the agent time a reporter measured.

Create Date: 2026-11-28
Revision ID: 0095
Revises: 0094

Contract v1 gains three optional record properties, sent together or not at
all; entries store them:

- ``active_seconds`` (Integer, nullable): the summed active seconds of the
  bucket's agent threads.
- ``active_spans`` (TSTZMULTIRANGE, nullable): the union of their active
  intervals, half-open ``[start, end)`` ranges.
- ``active_time_version`` (SmallInteger, nullable): the definition version the
  reporter used.

Check constraint ``ck_ai_usage_entries_active_time``: the three are all
``NULL`` (not measured) or all set, and ``active_seconds >= 0``. Existing
entries read as not measured. No index: every query that reads the columns
already selects entries by issue, project or user.

Nullable columns without a default only touch the catalog, so the table is not
rewritten. The downgrade drops the constraint and the three columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None

_CHECK = (
    "(active_seconds IS NULL AND active_spans IS NULL AND active_time_version IS NULL)"
    " OR (active_seconds IS NOT NULL AND active_spans IS NOT NULL AND active_time_version IS NOT NULL"
    " AND active_seconds >= 0)"
)


def upgrade() -> None:
    op.add_column("ai_usage_entries", sa.Column("active_seconds", sa.Integer(), nullable=True))
    op.add_column("ai_usage_entries", sa.Column("active_spans", postgresql.TSTZMULTIRANGE(), nullable=True))
    op.add_column("ai_usage_entries", sa.Column("active_time_version", sa.SmallInteger(), nullable=True))
    op.create_check_constraint("ck_ai_usage_entries_active_time", "ai_usage_entries", _CHECK)


def downgrade() -> None:
    op.drop_constraint("ck_ai_usage_entries_active_time", "ai_usage_entries", type_="check")
    op.drop_column("ai_usage_entries", "active_time_version")
    op.drop_column("ai_usage_entries", "active_spans")
    op.drop_column("ai_usage_entries", "active_seconds")
