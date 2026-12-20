"""Replace the AI usage long-context constraint on existing databases.

Revision ID: 0163
Revises: 0162
"""

from alembic import op

revision = "0163"
down_revision = "0162"
branch_labels = None
depends_on = None

_TABLE = "ai_usage_entries"
_CONSTRAINT = "ck_ai_usage_entries_long_context_counts"

# Match the portable check installed by 0149 on a fresh database.
_PORTABLE_CHECK = (
    "long_context IS NULL OR jsonb_typeof(long_context) = 'null' OR (jsonb_typeof(long_context) = 'object' "
    "AND jsonb_path_query_array(long_context, '$.*')::text "
    "~ '^[[]((null|[0-9]{1,13})(, (null|[0-9]{1,13}))*)?[]]$')"
)

# Restore the shipped 0.19.0 check on downgrade. It needs PostgreSQL 17+.
_LEGACY_CHECK = (
    "long_context IS NULL OR jsonb_typeof(long_context) = 'null' OR (jsonb_typeof(long_context) = 'object' "
    "AND NOT jsonb_path_exists(long_context, "
    """'strict $.* ? (@.type() != "null" && (@.type() != "number" """
    """|| !(@.string() like_regex "^[0-9]{1,13}$")))'))"""
)


def _replace_check(expression: str) -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, expression, postgresql_not_valid=True)
    op.execute(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_CONSTRAINT}")


def upgrade() -> None:
    _replace_check(_PORTABLE_CHECK)


def downgrade() -> None:
    _replace_check(_LEGACY_CHECK)
