"""AI usage entries accept the attribution method ``mcp_created``.

Create Date: 2026-11-30
Revision ID: 0102
Revises: 0101

- ``mcp_created``: the one issue an unattended agent session created over MCP
  when it marked none (``specivo.services.unattended_attribution``). It is
  kept apart from ``mcp_session`` so that a mark made later in the run
  replaces it on a replay.

Only the check constraint changes; no row has the new value yet. The
downgrade maps it back to ``mcp_session`` and restores the old constraint.
"""

from alembic import op

revision = "0102"
down_revision = "0101"
branch_labels = None
depends_on = None

_OLD = ("explicit", "env", "agent_log", "mcp_session", "commit", "branch", "repo", "manual", "none")
_NEW = ("explicit", "env", "agent_log", "mcp_session", "mcp_created", "commit", "branch", "repo", "manual", "none")
_NAME = "ck_ai_usage_entries_attribution_method"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.drop_constraint(_NAME, "ai_usage_entries", type_="check")
    op.create_check_constraint(_NAME, "ai_usage_entries", _in("attribution_method", _NEW))


def downgrade() -> None:
    op.execute(
        "UPDATE ai_usage_entries SET attribution_method = 'mcp_session' WHERE attribution_method = 'mcp_created'"
    )
    op.drop_constraint(_NAME, "ai_usage_entries", type_="check")
    op.create_check_constraint(_NAME, "ai_usage_entries", _in("attribution_method", _OLD))
