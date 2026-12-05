"""Rebuild the link graph of every project, for [[KEY:Page]] links and wiki:KEY/slug mentions.

Create Date: 2026-12-05
Revision ID: 0124
Revises: 0123

``[[KEY:Page]]`` now links to a page of project ``KEY``'s wiki, and a bare
``wiki:KEY/slug`` in text is a mention of that page. Before, ``[[KEY:Page]]``
was stored as a link to a page of the text's own wiki under a slug that ran key
and title together (``[[OPS:Runbook]]`` became ``opsrunbook``), and mentions
were not stored at all, so no stored row tells which texts hold them. The links
are derived from the text, so this migration rewrites no link: it marks every
project as never fully indexed (``links_rebuilt_at`` NULL), and the hourly link
graph backfill rebuilds each project with the new reading, as the "Last
rebuilt" line of the project's Link graph card shows.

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
    op.execute("UPDATE projects SET links_rebuilt_at = NULL")


def downgrade() -> None:
    pass
