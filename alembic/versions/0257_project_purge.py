"""Record projects awaiting background deletion and their progress."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0257"
down_revision = "0252"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("deleting_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("projects", sa.Column("purge_progress", postgresql.JSONB(), nullable=True))
    op.create_index(
        "ix_projects_deleting_at", "projects", ["deleting_at"], postgresql_where=sa.text("deleting_at IS NOT NULL")
    )


def downgrade() -> None:
    # Completed purges are irreversible. Finish outstanding ones before downgrading,
    # since revealing a partly purged project would show incomplete data.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM projects WHERE deleting_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Finish pending project purges before downgrading';
            END IF;
        END $$;
    """)
    op.drop_index("ix_projects_deleting_at", table_name="projects")
    op.drop_column("projects", "purge_progress")
    op.drop_column("projects", "deleting_at")
