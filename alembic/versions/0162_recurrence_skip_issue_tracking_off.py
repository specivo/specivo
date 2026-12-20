"""Allow the skip reason ``issue_tracking_off`` on recurrence exceptions.

Create Date: 2026-12-20
Revision ID: 0162
Revises: 0161

The recurring generator no longer creates issues in a project whose issue
tracking module is off: it records each due occurrence as skipped with
``issue_tracking_off``. ``ck_recurrence_exceptions_reason`` gains the value.
No row changes on the upgrade. The downgrade keeps such skips (so the
occurrences are not created in a burst) and clears their reason, which the old
check does not allow.
"""

from alembic import op

revision = "0162"
down_revision = "0161"
branch_labels = None
depends_on = None

_EXCEPTIONS = "recurrence_exceptions"
_REASON_CHECK = "ck_recurrence_exceptions_reason"

# The same as REASON_CHECK_SQL of specivo.models.recurrence_exception, copied so a later change of the model
# leaves this as it ran.
_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive', 'last_writer_not_permitted',"
    " 'last_writer_inactive', 'last_writer_reassigned', 'issue_tracking_off'))"
)
# The 0140 form, for the downgrade.
_OLD_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive', 'last_writer_not_permitted',"
    " 'last_writer_inactive', 'last_writer_reassigned'))"
)


def upgrade() -> None:
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, _REASON_SQL)


def downgrade() -> None:
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")
    op.execute("UPDATE recurrence_exceptions SET reason = NULL WHERE reason = 'issue_tracking_off'")
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, _OLD_REASON_SQL)
