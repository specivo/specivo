"""Store keyword link suggestions and their derived full-text profiles.

Revision ID: 0175
Revises: 0174
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0175"
down_revision = "0174"
branch_labels = None
depends_on = None

_CHECK = "ck_entity_suggestions_method_model"
_SUGGESTIONS = "entity_suggestions"


def upgrade() -> None:
    op.add_column(_SUGGESTIONS, sa.Column("method", sa.String(10), nullable=False, server_default="embedding"))
    op.alter_column(_SUGGESTIONS, "model_id", existing_type=sa.Integer(), nullable=True)
    op.create_check_constraint(
        _CHECK,
        _SUGGESTIONS,
        "(method = 'embedding' AND model_id IS NOT NULL) OR (method = 'keyword' AND model_id IS NULL)",
    )
    op.create_table(
        "entity_keyword_profiles",
        sa.Column(
            "search_source_id", sa.Integer(), sa.ForeignKey("search_sources.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("lexemes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("weights", postgresql.ARRAY(sa.REAL()), nullable=False),
        sa.Column("frequencies", postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_entity_keyword_profiles_lexemes", "entity_keyword_profiles", ["lexemes"], postgresql_using="gin"
    )
    op.create_table(
        "project_lexeme_stats",
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("lexeme", sa.Text(), primary_key=True),
        sa.Column("ndoc", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("project_lexeme_stats")
    op.drop_table("entity_keyword_profiles")
    op.execute("DELETE FROM entity_suggestions WHERE method = 'keyword'")
    op.drop_constraint(_CHECK, _SUGGESTIONS, type_="check")
    op.alter_column(_SUGGESTIONS, "model_id", existing_type=sa.Integer(), nullable=False)
    op.drop_column(_SUGGESTIONS, "method")
