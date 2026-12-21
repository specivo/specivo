"""Track graph refreshes requested by project key changes.

Revision ID: 0175
Revises: 0171
"""

import sqlalchemy as sa

from alembic import op

revision = "0175"
down_revision = "0171"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("links_key_refresh_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "links_key_refresh_at")
