"""Drop the kill switch tables and ``hermes_receivers.killed_at``.

Create Date: 2026-12-20
Revision ID: 0161
Revises: 0160

The kill switch API was never mounted, so nothing wrote these: its router,
service and the ``KILL_TOKEN`` setting are gone. Revoking an agent's API keys
and credentials, deactivating the agent and switching its Hermes receivers off
cover what it was for.

**kill_events, kill_trigger_configs.** Dropped.

**hermes_receivers.killed_at.** Dropped. A receiver that was stopped by a kill
(``killed_at`` set) is switched off first (``is_active = false``), so the
upgrade turns no stopped receiver back on. The downgrade adds the column back
empty; such a receiver stays switched off.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0161"
down_revision = "0160"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE hermes_receivers SET is_active = false WHERE killed_at IS NOT NULL")
    op.drop_column("hermes_receivers", "killed_at")
    op.drop_table("kill_trigger_configs")
    op.drop_table("kill_events")


def downgrade() -> None:
    op.create_table(
        "kill_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(length=20), nullable=False),
        sa.Column("target_type", sa.String(length=30), nullable=True),
        sa.Column("target_id", sa.Integer(), nullable=True),
        sa.Column("triggered_by", sa.String(length=50), nullable=False),
        sa.Column("trigger_reason", sa.Text(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "kill_trigger_configs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metric", sa.String(length=50), nullable=False),
        sa.Column("threshold", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=20), nullable=False),
        sa.Column("cooldown_seconds", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metric"),
    )
    op.add_column("hermes_receivers", sa.Column("killed_at", sa.DateTime(timezone=True), nullable=True))
