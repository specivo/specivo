"""Record how a journal entry was created."""

import sqlalchemy as sa

from alembic import op

revision = "0227"
down_revision = "0226"
branch_labels = None
depends_on = None

_SOURCE_CHECK = "ck_journals_source"


def upgrade() -> None:
    op.add_column("journals", sa.Column("source", sa.String(20), server_default="web", nullable=False))
    op.create_check_constraint(_SOURCE_CHECK, "journals", "source IN ('web', 'api', 'mcp', 'import', 'email')")


def downgrade() -> None:
    op.drop_constraint(_SOURCE_CHECK, "journals", type_="check")
    op.drop_column("journals", "source")
