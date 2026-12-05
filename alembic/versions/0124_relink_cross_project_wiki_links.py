"""Rebuild the link graph of projects whose texts may hold [[KEY:Page]] links.

Create Date: 2026-12-05
Revision ID: 0124
Revises: 0123

``[[KEY:Page]]`` now links to a page of project ``KEY``'s wiki. Before, it was
stored as a link to a page of the text's own wiki under a slug that ran key and
title together (``[[OPS:Runbook]]`` became ``opsrunbook``), which no page has,
so every such link is an unresolved ``wiki_link`` row. The links are derived
from the text, so this migration rewrites no link: it marks every project with
an unresolved ``wiki_link`` as never fully indexed (``links_rebuilt_at`` NULL),
and the hourly link graph backfill rebuilds those projects with the new
reading, as the "Last rebuilt" line of the project's Link graph card shows.
(Most of those projects only have a misspelled or not yet written page; the
rebuild changes nothing for them.)

Downgrade: nothing to undo. A project still waiting for its rebuild keeps
``links_rebuilt_at`` NULL, and the backfill then rebuilds it with the old
reading, which is what the old code stores anyway.
"""

from __future__ import annotations

from alembic import op

revision = "0124"
down_revision = "0123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE projects SET links_rebuilt_at = NULL
        WHERE links_rebuilt_at IS NOT NULL
          AND id IN (
            SELECT source_project_id FROM entity_links
            WHERE kind = 'wiki_link'
              AND target_type = 'wiki_page'
              AND target_wiki_page_id IS NULL
          )
        """
    )


def downgrade() -> None:
    pass
