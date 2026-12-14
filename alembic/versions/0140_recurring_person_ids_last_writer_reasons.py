"""Recurring patterns keep a deleted person's id; skips name the last writer's refusals.

Create Date: 2026-12-14
Revision ID: 0140
Revises: 0139

``recurring_patterns.author_person_id`` and ``last_writer_person_id`` lose
their foreign keys to ``users`` (``ON DELETE SET NULL``) and the partial
indexes that served them; the values stay as they are. They record the
person an agent worked for when it saved the pattern, and generation skips
the series while the agent's ``works_for_id`` differs. With the foreign key,
deleting that person turned the id into NULL, which matches an agent made to
work for nobody: a series stopped for the deleted person resumed,
autonomous. A plain id of a deleted person matches no ``works_for_id``, so
the series stays stopped until someone saves it again or takes it over.

``recurrence_exceptions`` gets three more generator skip reasons, for the
agent that saved a pattern last when it is not the author:
``last_writer_not_permitted`` (with ``missing_permission``),
``last_writer_inactive`` and ``last_writer_reassigned``
(``ck_recurrence_exceptions_reason``, ``ck_recurrence_exceptions_missing_permission``).
Upgrade moves the ``on_behalf_of_*`` skips of patterns whose author is a
person to them: only the last writer's check could have recorded those. The
skips of an agent's pattern stay as they are (the author's check and the
last writer's both record ``on_behalf_of_*`` there, and which one did was
not kept).
The move reads the author as it is now: a pattern an agent authored and a
person later took over has its ``on_behalf_of_*`` skips from the agent's
time moved too, so they are labelled the last writer's though the author's
check may have recorded them. Telling them apart would need the time of
each take-over, which only the audit log keeps; the label is cosmetic (both
name the agent's person and the permission), so the upgrade lives with it.

A series that already resumed because its person was deleted before this
upgrade cannot be told from an autonomous agent's: the id was overwritten.

Downgrade: the ``last_writer_*`` skips go back to ``on_behalf_of_*``, the
constraints to the 0123 forms; ids of persons deleted since the upgrade
become NULL (as ``ON DELETE SET NULL`` would have made them), then the
foreign keys and indexes come back. Do not downgrade an instance where such
persons were deleted: their ids become NULL, and the series stopped for
them resume as an autonomous agent's.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0140"
down_revision = "0139"
branch_labels = None
depends_on = None

_PATTERNS = "recurring_patterns"
_COLUMNS = (
    ("author_person_id", "ix_recurring_patterns_author_person_id"),
    ("last_writer_person_id", "ix_recurring_patterns_last_writer_person_id"),
)

_EXCEPTIONS = "recurrence_exceptions"
_REASON_CHECK = "ck_recurrence_exceptions_reason"
_PERMISSION_CHECK = "ck_recurrence_exceptions_missing_permission"

# The same as REASON_CHECK_SQL and MISSING_PERMISSION_CHECK_SQL of specivo.models.recurrence_exception, copied so
# a later change of the model leaves this as it ran.
_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive', 'last_writer_not_permitted',"
    " 'last_writer_inactive', 'last_writer_reassigned'))"
)
_PERMISSION_SQL = (
    "missing_permission IS NULL OR (reason IS NOT NULL AND"
    " reason IN ('on_behalf_of_not_permitted', 'author_not_permitted', 'last_writer_not_permitted')"
    " AND missing_permission IN ('add_issues', 'set_issues_private'))"
)

# The 0123 (reason) and 0121 (missing permission) forms, for the downgrade.
_OLD_REASON_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive'))"
)
_OLD_PERMISSION_SQL = (
    "missing_permission IS NULL OR (reason IS NOT NULL AND ("
    "(reason = 'on_behalf_of_not_permitted' AND missing_permission IN ('add_issues', 'set_issues_private'))"
    " OR (reason = 'author_not_permitted' AND missing_permission IN ('add_issues', 'set_issues_private'))))"
)

# A person's pattern: an ``on_behalf_of_*`` skip came from the last writer's check.
_TO_LAST_WRITER = """
UPDATE recurrence_exceptions e
   SET reason = 'last_writer_' || substr(e.reason, length('on_behalf_of_') + 1)
  FROM recurring_patterns p, users u
 WHERE p.id = e.recurring_pattern_id
   AND u.id = p.author_id
   AND NOT u.is_service_account
   AND e.reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive', 'on_behalf_of_reassigned')
"""

_FROM_LAST_WRITER = """
UPDATE recurrence_exceptions
   SET reason = 'on_behalf_of_' || substr(reason, length('last_writer_') + 1)
 WHERE reason IN ('last_writer_not_permitted', 'last_writer_inactive', 'last_writer_reassigned')
"""


def _drop_checks() -> None:
    op.drop_constraint(_PERMISSION_CHECK, _EXCEPTIONS, type_="check")
    op.drop_constraint(_REASON_CHECK, _EXCEPTIONS, type_="check")


def _create_checks(reason_sql: str, permission_sql: str) -> None:
    op.create_check_constraint(_REASON_CHECK, _EXCEPTIONS, reason_sql)
    op.create_check_constraint(_PERMISSION_CHECK, _EXCEPTIONS, permission_sql)


def _person_foreign_keys() -> list[str]:
    """The names of the foreign keys on the person columns (named by PostgreSQL when 0123 added them)."""
    columns = {column for column, _index in _COLUMNS}
    keys = sa.inspect(op.get_bind()).get_foreign_keys(_PATTERNS)
    return [str(key["name"]) for key in keys if set(key["constrained_columns"]) <= columns and key["name"]]


def upgrade() -> None:
    for name in _person_foreign_keys():
        op.drop_constraint(name, _PATTERNS, type_="foreignkey")
    for _column, index in _COLUMNS:
        op.drop_index(index, table_name=_PATTERNS)
    _drop_checks()
    _create_checks(_REASON_SQL, _PERMISSION_SQL)
    op.execute(_TO_LAST_WRITER)


def downgrade() -> None:
    _drop_checks()
    op.execute(_FROM_LAST_WRITER)
    _create_checks(_OLD_REASON_SQL, _OLD_PERMISSION_SQL)
    for column, index in _COLUMNS:
        op.execute(
            f"UPDATE {_PATTERNS} SET {column} = NULL"  # noqa: S608 - module constants only
            f" WHERE {column} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = {_PATTERNS}.{column})"
        )
        op.create_foreign_key(None, _PATTERNS, "users", [column], ["id"], ondelete="SET NULL")
        op.create_index(index, _PATTERNS, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))
