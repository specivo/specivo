"""Index a project's issues in the keyword candidate order.

Revision ID: 0166
Revises: 0162
"""

from sqlalchemy import text

from alembic import op

revision = "0166"
down_revision = "0162"
branch_labels = None
depends_on = None

_INDEX = "ix_issues_project_id_id"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        valid = op.get_bind().scalar(
            text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": _INDEX}
        )
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON issues (project_id, id)")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
