"""Add external_image_copies: images from other sites that Specivo downloaded and serves itself."""

import sqlalchemy as sa

from alembic import op

revision = "0229"
down_revision = "0228"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "external_image_copies",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("host", sa.String(255), nullable=False, server_default=""),
        sa.Column("requester", sa.String(80), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("content_type", sa.String(30), nullable=True),
        sa.Column("byte_size", sa.BigInteger(), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("key", name="uq_external_image_copies_key"),
    )
    op.create_index("ix_external_image_copies_status_next", "external_image_copies", ["status", "next_attempt_at"])
    op.create_index("ix_external_image_copies_requester", "external_image_copies", ["requester"])
    op.create_index("ix_external_image_copies_host", "external_image_copies", ["host"])
    op.create_index("ix_external_image_copies_last_seen_at", "external_image_copies", ["last_seen_at"])


def downgrade() -> None:
    op.drop_index("ix_external_image_copies_last_seen_at", table_name="external_image_copies")
    op.drop_index("ix_external_image_copies_host", table_name="external_image_copies")
    op.drop_index("ix_external_image_copies_requester", table_name="external_image_copies")
    op.drop_index("ix_external_image_copies_status_next", table_name="external_image_copies")
    op.drop_table("external_image_copies")
