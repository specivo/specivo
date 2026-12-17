"""Index issues by date for the timeline (Gantt) and the calendar.

Create Date: 2026-12-17
Revision ID: 0151
Revises: 0150

The timeline and the calendar read a project's issues whose start or due date
falls in a range, and the timeline's default range is the span of the open
dated issues. With no index on either date they read every issue of the
project. Three partial B-trees, since most issues have no date:

- ``ix_issues_project_start_date`` on ``(project_id, start_date) WHERE
  start_date IS NOT NULL``;
- ``ix_issues_project_due_date`` on ``(project_id, due_date) WHERE due_date
  IS NOT NULL``;
- ``ix_issues_project_dated_status`` on ``(project_id, status_id) WHERE
  start_date IS NOT NULL OR due_date IS NOT NULL``: the open dated issues
  (the default range, and open issues with a start and no due date, whose bar
  runs until today), read by their status rather than every dated issue.

All are built with ``CREATE INDEX CONCURRENTLY`` (outside the upgrade's
transaction), so creating and editing issues goes on during the build. Each
build reads ``issues`` twice and waits for the transactions running when it
starts. On a test instance with 600,000 issues the three took about a second
together.

An upgrade interrupted during a build can be run again: an invalid index a
cancelled build left behind is dropped and built again.

Downgrade drops the indexes, concurrently too.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0151"
down_revision = "0150"
branch_labels = None
depends_on = None

#: Index name and body after ``ON issues``.
_INDEXES: tuple[tuple[str, str], ...] = (
    ("ix_issues_project_start_date", "(project_id, start_date) WHERE start_date IS NOT NULL"),
    ("ix_issues_project_due_date", "(project_id, due_date) WHERE due_date IS NOT NULL"),
    ("ix_issues_project_dated_status", "(project_id, status_id) WHERE start_date IS NOT NULL OR due_date IS NOT NULL"),
)


def _is_invalid(name: str) -> bool:
    """Whether *name* is an index a cancelled concurrent build left invalid."""
    valid = op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
    )
    return valid is False


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, body in _INDEXES:
            if _is_invalid(name):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON issues {body}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _body in reversed(_INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
