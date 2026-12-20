"""Record recurring skips when the template status is no longer allowed.

Revision ID: 0164
Revises: 0163

Downgrading preserves the skipped occurrences and clears the new reason,
so those occurrences cannot be created later in a burst.
"""

from alembic import op

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None

_EXCEPTIONS = "recurrence_exceptions"
_REASON_CHECK = "ck_recurrence_exceptions_reason"

_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive', 'last_writer_not_permitted',"
    " 'last_writer_inactive', 'last_writer_reassigned', 'issue_tracking_off', 'template_status_not_allowed'))"
)

_OLD_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive', 'last_writer_not_permitted',"
    " 'last_writer_inactive', 'last_writer_reassigned', 'issue_tracking_off'))"
)


def upgrade() -> None:
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, _REASON_SQL)


def downgrade() -> None:
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")
    op.execute("UPDATE recurrence_exceptions SET reason = NULL WHERE reason = 'template_status_not_allowed'")
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, _OLD_REASON_SQL)
