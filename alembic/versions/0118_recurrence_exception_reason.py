"""Recurrence exceptions record why the generator skipped an occurrence itself.

Create Date: 2026-12-04
Revision ID: 0118
Revises: 0117

Adds ``recurrence_exceptions.reason`` (nullable) and its check constraint. The
generator sets it on a skip it records because the person a pattern's agent
works for may no longer add issues in the project
(``on_behalf_of_not_permitted``) or is not active (``on_behalf_of_inactive``);
see ``specivo.services.recurring_generation``. Existing skips and overrides were
saved by someone and keep NULL; nothing needs to be run after the upgrade.

Downgrade: drops the constraint and the column. Skips the generator recorded
stay skips, without their reason.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0118"
down_revision = "0117"
branch_labels = None
depends_on = None

_TABLE = "recurrence_exceptions"
_CHECK = "ck_recurrence_exceptions_reason"
# The same as specivo.models.recurrence_exception.REASON_CHECK_SQL, copied so a later change of the model leaves
# this as it ran.
_SQL = "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive'))"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("reason", sa.String(40), nullable=True))
    op.create_check_constraint(_CHECK, _TABLE, _SQL)


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "reason")
