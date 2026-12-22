"""Restamp existing text links from their sources and retain their original write dates.

Rewrites every stored text link under an exclusive lock on ``entity_links``
(downtime on large graphs). The lock is waited for at most 30 seconds; a busy
table fails the migration with a message saying to retry when idle.

Revision ID: 0174
Revises: 0173
"""

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from alembic import op

revision = "0174"
down_revision = "0173"
branch_labels = None
depends_on = None

_SOURCE_DATE_UPDATES = (
    """
    UPDATE entity_links AS link
    SET indexed_at = link.created_at, created_at = issue.created_at
    FROM issues AS issue
    WHERE link.source_issue_id = issue.id
      AND link.kind IN ('wiki_link', 'mention', 'attachment_link')
    """,
    """
    UPDATE entity_links AS link
    SET indexed_at = link.created_at, created_at = journal.created_at
    FROM journals AS journal
    WHERE link.source_journal_id = journal.id
      AND link.kind IN ('wiki_link', 'mention', 'attachment_link')
    """,
    """
    UPDATE entity_links AS link
    SET indexed_at = link.created_at,
        created_at = LEAST(page.created_at, (
            SELECT content.created_at FROM wiki_contents AS content
            WHERE content.page_id = page.id ORDER BY content.version LIMIT 1
        ))
    FROM wiki_pages AS page
    WHERE link.source_wiki_page_id = page.id
      AND link.kind IN ('wiki_link', 'mention', 'attachment_link')
    """,
)


def _lock_links() -> None:
    op.execute("SET LOCAL lock_timeout = '30s'")
    try:
        op.execute("LOCK TABLE entity_links IN ACCESS EXCLUSIVE MODE")
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise RuntimeError("another session holds a lock on entity_links; retry when idle") from exc
        raise
    # The migrations run in one transaction: later ones wait for locks as usual.
    op.execute("SET LOCAL lock_timeout = DEFAULT")


def upgrade() -> None:
    _lock_links()
    op.add_column("entity_links", sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True))
    for stmt in _SOURCE_DATE_UPDATES:
        op.execute(stmt)


def downgrade() -> None:
    _lock_links()
    op.execute("UPDATE entity_links SET created_at = indexed_at WHERE indexed_at IS NOT NULL")
    op.drop_column("entity_links", "indexed_at")
