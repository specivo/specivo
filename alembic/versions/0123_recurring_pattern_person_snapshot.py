"""Recurring patterns record the person each agent saved them for.

Create Date: 2026-12-04
Revision ID: 0123
Revises: 0122

Adds ``recurring_patterns.author_person_id`` and
``recurring_patterns.last_writer_person_id`` (nullable, ``ON DELETE SET
NULL``, each with a partial index): the person the author, and the last
writer, worked for when they saved the pattern (an agent's ``works_for_id``;
NULL for a person or an autonomous agent). Generation acts for that person,
and while an agent's current ``works_for_id`` differs from it, the due
occurrences are skipped with the new reason ``on_behalf_of_reassigned``,
which the widened ``ck_recurrence_exceptions_reason`` allows (it names no
permission, so ``ck_recurrence_exceptions_missing_permission`` stays as it is).

Backfill: both columns take the current ``works_for_id`` of the author and of
the last writer. Who an agent worked for at an earlier save was never
recorded, so the person it works for now is the best data there is; every
existing series therefore keeps generating as before, for that person, until
an agent is moved to another one.

Downgrade: the skips recorded with ``on_behalf_of_reassigned`` stay skips,
without their reason (as a skip someone saved); the reason constraint goes
back to the 0121 form, and the indexes and columns are dropped (their foreign
keys go with them).
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0123"
down_revision = "0122"
branch_labels = None
depends_on = None

_TABLE = "recurring_patterns"
#: (column, index, the user column the backfill reads ``works_for_id`` from)
_COLUMNS = (
    ("author_person_id", "ix_recurring_patterns_author_person_id", "author_id"),
    ("last_writer_person_id", "ix_recurring_patterns_last_writer_person_id", "last_written_by_id"),
)

_EXCEPTIONS = "recurrence_exceptions"
_REASON_CHECK = "ck_recurrence_exceptions_reason"

# The same as REASON_CHECK_SQL of specivo.models.recurrence_exception, copied so a later change of the
# model leaves this as it ran.
_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive'))"
)
# The 0121 form, for the downgrade.
_OLD_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'author_not_permitted', 'author_inactive'))"
)

_CLEAR_REASSIGNED = """
UPDATE recurrence_exceptions
   SET reason = NULL, missing_permission = NULL
 WHERE reason = 'on_behalf_of_reassigned'
"""


def _backfill_sql(column: str, user_column: str) -> str:
    return (
        f"UPDATE {_TABLE} rp SET {column} = u.works_for_id"  # noqa: S608 - module constants only
        f" FROM users u WHERE u.id = rp.{user_column} AND u.works_for_id IS NOT NULL"
    )


def upgrade() -> None:
    for column, index, user_column in _COLUMNS:
        op.add_column(
            _TABLE, sa.Column(column, sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
        )
        op.create_index(index, _TABLE, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))
        op.execute(_backfill_sql(column, user_column))
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, _REASON_SQL)


def downgrade() -> None:
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")
    op.execute(_CLEAR_REASSIGNED)
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, _OLD_REASON_SQL)
    for column, index, _user_column in reversed(_COLUMNS):
        op.drop_index(index, table_name=_TABLE)
        op.drop_column(_TABLE, column)
