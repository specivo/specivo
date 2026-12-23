"""Speech service connection: one row with the service's URL, sealed key and webhook secret, and how results come back.

Create Date: 2026-12-23
Revision ID: 0203
Revises: 0201

``speech_connection`` holds at most one row (``id`` 1, a check constraint):
the base URL of a Specivo Speech service, its API key and the signing secret of
the webhook endpoint Specivo registers there (both ``secret_box`` tokens, never
plain text), the receiver mode (``webhook`` or ``poll``), the master switch,
the last capabilities snapshot and the last check's error.

Upgrade: the table is created empty; an instance without a speech service
behaves as before. Nothing needs to be run after it.

Downgrade: the table is dropped with the connection settings it holds (the
key must be entered again after a new upgrade).
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0203"
down_revision = "0201"
branch_labels = None
depends_on = None

_TABLE = "speech_connection"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("base_url", sa.String(500), nullable=False),
        sa.Column("api_key_encrypted", sa.Text(), nullable=True),
        sa.Column("receiver_mode", sa.String(10), server_default="poll", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("webhook_endpoint_id", sa.String(100), nullable=True),
        sa.Column("webhook_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("webhook_registered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("webhook_last_received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("webhook_last_rejected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("capabilities", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("capabilities_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_error", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("updated_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_speech_connection_single_row"),
        sa.CheckConstraint("receiver_mode IN ('webhook', 'poll')", name="ck_speech_connection_receiver_mode"),
        sa.ForeignKeyConstraint(["updated_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_speech_connection_updated_by_id", _TABLE, ["updated_by_id"])


def downgrade() -> None:
    op.drop_index("ix_speech_connection_updated_by_id", table_name=_TABLE)
    op.drop_table(_TABLE)
