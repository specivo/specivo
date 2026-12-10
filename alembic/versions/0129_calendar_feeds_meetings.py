"""Calendar feeds: meetings join the feeds that list every kind.

Create Date: 2026-12-09
Revision ID: 0129
Revises: 0128

Feeds gain the kind ``meetings``, on by default for new feeds. A feed made
before it stores the kinds its owner ticked; one that lists all four kinds
offered then (``issues``, ``versions``, ``sprints``, ``recurring``) meant
"everything", so the upgrade adds ``meetings`` to it. A feed that left a kind
out keeps exactly its choice.

The downgrade removes ``meetings`` from the feeds that list other kinds too.
A feed that lists only meetings keeps its list: the older code drops a kind
it does not know, and a stored list of unknown kinds gives an empty feed. An
empty list would mean "every kind" and widen the feed instead.
"""

from __future__ import annotations

from alembic import op

revision = "0129"
down_revision = "0128"
branch_labels = None
depends_on = None

_ALL_BEFORE = """'["issues", "versions", "sprints", "recurring"]'::jsonb"""


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE calendar_feeds
        SET options = jsonb_set(
            options,
            '{{kinds}}',
            (SELECT jsonb_agg(kind ORDER BY kind) FROM jsonb_array_elements_text(options->'kinds' || '["meetings"]') AS kind)
        )
        WHERE jsonb_typeof(options->'kinds') = 'array'
          AND options->'kinds' @> {_ALL_BEFORE}
          AND NOT options->'kinds' @> '["meetings"]'::jsonb
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE calendar_feeds
        SET options = jsonb_set(options, '{kinds}', (options->'kinds') - 'meetings')
        WHERE jsonb_typeof(options->'kinds') = 'array'
          AND options->'kinds' @> '["meetings"]'::jsonb
          AND jsonb_array_length(options->'kinds') > 1
        """
    )
