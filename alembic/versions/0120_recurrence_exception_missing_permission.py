"""Generator skips record the permission the agent's person lacked.

Create Date: 2026-12-04
Revision ID: 0120
Revises: 0119

Adds ``recurrence_exceptions.missing_permission`` (nullable) and its check
constraint. A skip the generator records with the reason
``on_behalf_of_not_permitted`` names the permission the person an agent works
for lacked: ``add_issues``, or ``set_issues_private`` for a pattern whose
privacy differs from its tracker's default. Every other row keeps NULL.

Backfill: the generator asked the person only for ``add_issues`` until
2026-12-04 17:45 UTC, when the ``set_issues_private`` check was added, so a
refused skip last written before then lacked ``add_issues``. Later refused
skips cannot be told apart from the stored data and keep NULL (shown as a
missing permission without its name). Nothing needs to be run after the
upgrade.

Downgrade: drops the constraint and the column; the skips keep their reason.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0120"
down_revision = "0119"
branch_labels = None
depends_on = None

_TABLE = "recurrence_exceptions"
_COLUMN = "missing_permission"
_CHECK = "ck_recurrence_exceptions_missing_permission"
# The same as specivo.models.recurrence_exception.MISSING_PERMISSION_CHECK_SQL, copied so a later change of the
# model leaves this as it ran.
_SQL = (
    "missing_permission IS NULL OR (reason IS NOT NULL AND reason = 'on_behalf_of_not_permitted'"
    " AND missing_permission IN ('add_issues', 'set_issues_private'))"
)
_BACKFILL = """
UPDATE recurrence_exceptions
   SET missing_permission = 'add_issues'
 WHERE reason = 'on_behalf_of_not_permitted'
   AND missing_permission IS NULL
   AND updated_at < TIMESTAMPTZ '2026-12-04 17:45:00+00'
"""


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(40), nullable=True))
    op.create_check_constraint(_CHECK, _TABLE, _SQL)
    op.execute(_BACKFILL)


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
