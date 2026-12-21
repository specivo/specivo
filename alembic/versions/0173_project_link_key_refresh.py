"""Track graph refreshes requested by project key changes.

Adds the queue of key changes the link graph backfill still has to look up
(``project_key_refresh_requests``), and on ``projects`` the pending refresh
stamp and the count of failed refresh rebuilds. Existing projects start with
nothing pending.

Revision ID: 0173
Revises: 0172
"""

import sqlalchemy as sa

from alembic import op

revision = "0173"
down_revision = "0172"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("links_key_refresh_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "projects",
        sa.Column("links_key_refresh_attempts", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.create_table(
        "project_key_refresh_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("project_key_refresh_requests")
    op.drop_column("projects", "links_key_refresh_attempts")
    op.drop_column("projects", "links_key_refresh_at")
