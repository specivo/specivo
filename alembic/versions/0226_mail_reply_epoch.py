"""Add the revocation epoch for reply-by-email capabilities."""

import sqlalchemy as sa

from alembic import op

revision = "0226"
down_revision = "0205"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("mail_reply_epoch", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "mail_reply_epoch")
