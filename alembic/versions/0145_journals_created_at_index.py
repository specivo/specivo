"""Index journals by time, so the dashboard activity feed reads its page in order.

Create Date: 2026-12-14
Revision ID: 0145
Revises: 0144

The dashboard feed takes the newest journals a reader may see. With only a
BRIN index on ``created_at`` and ``(project_id, created_at)``, Postgres read
every journal of the reachable projects and sorted them before keeping the
first sixty. ``ix_journals_created_at_id`` on ``(created_at DESC, id DESC)``
hands them over newest first, so the read stops after its page.

Building takes a ``SHARE`` lock on ``journals`` (reads go on, writes wait),
held until the whole upgrade commits. It took 0.3 s for 2 million journals in
a test; budget a few minutes per hundred million. A large instance can build it beforehand without blocking
writes, with the same name, and the upgrade then skips it::

    CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_journals_created_at_id
        ON journals (created_at DESC, id DESC);

Downgrade drops the index.
"""

from alembic import op

revision = "0145"
down_revision = "0144"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_journals_created_at_id ON journals (created_at DESC, id DESC)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_journals_created_at_id")
