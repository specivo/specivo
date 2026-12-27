"""Repository integrations get a replay key.

Create Date: 2026-12-27
Revision ID: 0252
Revises: 0248

``repository_integrations.replay_key_encrypted``: the encrypted key that signs
replayed new issues and nothing else. No integration has one after the upgrade.

Downgrade drops the column: replay keys made meanwhile stop working.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0252"
down_revision = "0248"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("repository_integrations", sa.Column("replay_key_encrypted", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("repository_integrations", "replay_key_encrypted")
