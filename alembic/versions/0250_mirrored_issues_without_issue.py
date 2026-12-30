"""Index the mirror's rows without an issue by project.

Create Date: 2026-12-27
Revision ID: 0250
Revises: 0248

Connecting another repository takes back the marks the integration left on
issues that were gone before they were mirrored. Those rows have no issue and
no integration, so finding them read every link of the project, or the whole
table. The new partial index holds only the rows without an issue.

The table is new in this release and small, so the index is built in the
migration's transaction. The downgrade drops it.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0250"
down_revision = "0248"
branch_labels = None
depends_on = None

_INDEX = "ix_mirrored_issues_without_issue"


def upgrade() -> None:
    op.create_index(_INDEX, "mirrored_issues", ["project_id"], postgresql_where=sa.text("issue_id IS NULL"))


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="mirrored_issues")
