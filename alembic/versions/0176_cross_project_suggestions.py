"""Record both project scopes for link suggestions.

Revision ID: 0176
Revises: 0175
"""

import sqlalchemy as sa

from alembic import op

revision = "0176"
down_revision = "0175"
branch_labels = None
depends_on = None

_TABLE = "entity_suggestions"
_FK = "fk_entity_suggestions_target_project_id"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("target_project_id", sa.Integer()))
    op.execute("UPDATE entity_suggestions SET target_project_id = project_id")
    op.alter_column(_TABLE, "target_project_id", existing_type=sa.Integer(), nullable=False)
    op.create_foreign_key(_FK, _TABLE, "projects", ["target_project_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_entity_suggestions_target_project_id", _TABLE, ["target_project_id"])


def downgrade() -> None:
    op.execute("DELETE FROM entity_suggestions WHERE target_project_id <> project_id")
    op.execute("DELETE FROM settings WHERE key = 'similar_links_cross_project'")
    op.drop_index("ix_entity_suggestions_target_project_id", table_name=_TABLE)
    op.drop_constraint(_FK, _TABLE, type_="foreignkey")
    op.drop_column(_TABLE, "target_project_id")
