"""Distinguish the initial description snapshot from issue activity."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0239"
down_revision = "0238"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "journals",
        sa.Column("is_description_baseline", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # Issue creation and its snapshot use the same transaction timestamp. Keep
    # imported changes and journals with comments or additional details visible.
    op.execute(
        """
        UPDATE journals AS j
        SET is_description_baseline = true
        FROM issues AS i
        WHERE j.issue_id = i.id
          AND j.sequence = 1
          AND j.user_id = i.author_id
          AND j.created_at = i.created_at
          AND j.source <> 'import'
          AND j.notes IS NULL
          AND NOT j.is_private
          AND EXISTS (
              SELECT 1 FROM journal_details AS d
              WHERE d.journal_id = j.id AND d.property = 'attr' AND d.prop_key = 'description'
                AND d.old_value IS NULL AND d.new_value <> ''
                AND NOT EXISTS (
                    SELECT 1 FROM journal_details AS other
                    WHERE other.journal_id = j.id AND other.id <> d.id
                )
          )
        """
    )


def downgrade() -> None:
    op.drop_column("journals", "is_description_baseline")
