"""Constrain the inbound notice timestamp to completed normal mail."""

import sqlalchemy as sa

from alembic import op

revision = "0228"
down_revision = "0227"
branch_labels = None
depends_on = None

_CHECK = "ck_inbound_messages_notice_sent"


def upgrade() -> None:
    # The original inbound table already reserved this column.
    op.add_column(
        "inbound_messages",
        sa.Column("notice_sent_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.create_check_constraint(
        _CHECK,
        "inbound_messages",
        "notice_sent_at IS NULL OR (processed_at IS NOT NULL AND classification IS NOT DISTINCT FROM 'normal')",
    )


def downgrade() -> None:
    # The column is part of the 0227 schema. Keep it and any recorded timestamps.
    op.drop_constraint(_CHECK, "inbound_messages", type_="check")
