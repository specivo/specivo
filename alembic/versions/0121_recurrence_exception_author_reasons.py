"""Generator skips can record that the pattern's author was refused.

Create Date: 2026-12-04
Revision ID: 0121
Revises: 0120

Widens two check constraints of ``recurrence_exceptions``. The generator now
checks a pattern's author before each run: the author must be active and hold
``add_issues`` in the project (and ``set_issues_private`` for a pattern whose
privacy differs from its tracker's default). When not, it records each due
occurrence as skipped with the reason ``author_inactive`` or
``author_not_permitted``; the latter names the permission in
``missing_permission``. No rows change on the upgrade.

Before upgrading, look for enabled patterns whose author would be refused: from
the first generation run after the upgrade their due occurrences are skipped
(and never created later). Take each one over, or give its author access back.
This query lists the likely ones (direct memberships only; an administrator
passes; group memberships and a public project's non-member role are not
counted, so check the ones it lists)::

    SELECT p.key, rp.id, rp.name, u.login, u.status
      FROM recurring_patterns rp
      JOIN projects p ON p.id = rp.project_id
      JOIN users u ON u.id = rp.author_id
     WHERE rp.enabled
       AND (u.status <> 'active' OR (NOT u.is_admin AND NOT EXISTS (
            SELECT 1 FROM members m
              JOIN member_roles mr ON mr.member_id = m.id
              JOIN roles r ON r.id = mr.role_id
             WHERE m.project_id = rp.project_id AND m.user_id = u.id
               AND (r.permissions ? 'add_issues' OR r.permissions ? '*'))));

Downgrade: the skips recorded with an author reason stay skips, without their
reason and permission (as a skip someone saved), and the constraints go back to
the 0120 form.
"""

from __future__ import annotations

from alembic import op

revision = "0121"
down_revision = "0120"
branch_labels = None
depends_on = None

_TABLE = "recurrence_exceptions"
_REASON_CHECK = "ck_recurrence_exceptions_reason"
_PERMISSION_CHECK = "ck_recurrence_exceptions_missing_permission"

# The same as REASON_CHECK_SQL and MISSING_PERMISSION_CHECK_SQL of specivo.models.recurrence_exception, copied so
# a later change of the model leaves this as it ran.
_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'author_not_permitted', 'author_inactive'))"
)
_PERMISSION_SQL = (
    "missing_permission IS NULL OR (reason IS NOT NULL AND ("
    "(reason = 'on_behalf_of_not_permitted' AND missing_permission IN ('add_issues', 'set_issues_private'))"
    " OR (reason = 'author_not_permitted' AND missing_permission IN ('add_issues', 'set_issues_private'))))"
)

# The 0120 forms, for the downgrade.
_OLD_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive'))"
)
_OLD_PERMISSION_SQL = (
    "missing_permission IS NULL OR (reason IS NOT NULL AND reason = 'on_behalf_of_not_permitted'"
    " AND missing_permission IN ('add_issues', 'set_issues_private'))"
)

_CLEAR_AUTHOR_REASONS = """
UPDATE recurrence_exceptions
   SET reason = NULL, missing_permission = NULL
 WHERE reason IN ('author_not_permitted', 'author_inactive')
"""


def _drop() -> None:
    op.drop_constraint(_PERMISSION_CHECK, _TABLE, type_="check")
    op.drop_constraint(_REASON_CHECK, _TABLE, type_="check")


def _create(reason_sql: str, permission_sql: str) -> None:
    op.create_check_constraint(_REASON_CHECK, _TABLE, reason_sql)
    op.create_check_constraint(_PERMISSION_CHECK, _TABLE, permission_sql)


def upgrade() -> None:
    _drop()
    _create(_REASON_SQL, _PERMISSION_SQL)


def downgrade() -> None:
    _drop()
    op.execute(_CLEAR_AUTHOR_REASONS)
    _create(_OLD_REASON_SQL, _OLD_PERMISSION_SQL)
