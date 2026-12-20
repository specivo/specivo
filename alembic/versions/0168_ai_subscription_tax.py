"""Record invoice tax and the recoverable share on AI billing accounts.

Revision ID: 0168
Revises: 0163
"""

import sqlalchemy as sa

from alembic import op

revision = "0168"
down_revision = "0163"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_subscriptions", sa.Column("tax_amount", sa.Numeric(20, 8), nullable=True))
    op.create_check_constraint("ck_ai_subscriptions_tax_amount", "ai_subscriptions", "tax_amount BETWEEN 0 AND amount")
    op.add_column("ai_billing_accounts", sa.Column("tax_recoverable_share", sa.Numeric(5, 4), nullable=True))
    op.create_check_constraint(
        "ck_ai_billing_accounts_tax_recoverable_share", "ai_billing_accounts", "tax_recoverable_share BETWEEN 0 AND 1"
    )


def downgrade() -> None:
    op.drop_constraint("ck_ai_billing_accounts_tax_recoverable_share", "ai_billing_accounts", type_="check")
    op.drop_column("ai_billing_accounts", "tax_recoverable_share")
    op.drop_constraint("ck_ai_subscriptions_tax_amount", "ai_subscriptions", type_="check")
    op.drop_column("ai_subscriptions", "tax_amount")
