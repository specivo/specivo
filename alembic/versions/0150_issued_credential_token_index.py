"""Index credential token hashes for validation.

Revision ID: 0150
Revises: 0149
"""

from alembic import op

revision = "0150"
down_revision = "0149"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_issued_credentials_token_hash", "issued_credentials", ["token_hash"])


def downgrade() -> None:
    op.drop_index("ix_issued_credentials_token_hash", table_name="issued_credentials")
