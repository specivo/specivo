"""The database schema matches the models: autogenerate finds nothing to change on a database at head.

Create Date: 2026-12-03
Revision ID: 0108
Revises: 0107

Where the models were right and the database had drifted:

- ``journals.api_key_id`` and ``agent_sessions.api_key_id`` become ``BIGINT``,
  the type of ``api_keys.id`` they reference.
- ``external_systems.is_active`` becomes ``NOT NULL`` with the default ``true``.
  The only writer always sets it, and the API schema reads it as a plain
  boolean; a ``NULL`` (written outside the application) becomes ``true``.
- ``idx_wiki_contents_page_version`` ``(page_id, version DESC)`` is dropped: the
  unique index ``uq_wiki_contents_page_version`` ``(page_id, version)`` serves
  the same lookups, scanned backwards.
- ``ix_attachments_content_hash`` and ``ix_attachments_metadata_gin`` are
  dropped: nothing filters attachments by hash or by metadata, so both only cost
  writes and space.

The downgrade restores the column types, allows ``NULL`` again and drops the
default (rows the upgrade set to ``true`` stay ``true``), and recreates the
three indexes.
"""

from __future__ import annotations

from alembic import op

revision = "0108"
down_revision = "0107"
branch_labels = None
depends_on = None

_API_KEY_COLUMNS = (("journals", "api_key_id"), ("agent_sessions", "api_key_id"))


def upgrade() -> None:
    for table, column in _API_KEY_COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT")
    op.execute("UPDATE external_systems SET is_active = true WHERE is_active IS NULL")
    op.execute("ALTER TABLE external_systems ALTER COLUMN is_active SET DEFAULT true")
    op.execute("ALTER TABLE external_systems ALTER COLUMN is_active SET NOT NULL")
    op.execute("DROP INDEX IF EXISTS idx_wiki_contents_page_version")
    op.execute("DROP INDEX IF EXISTS ix_attachments_content_hash")
    op.execute("DROP INDEX IF EXISTS ix_attachments_metadata_gin")


def downgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_attachments_metadata_gin ON attachments USING gin (metadata)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_attachments_content_hash ON attachments (content_hash)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_wiki_contents_page_version ON wiki_contents (page_id, version DESC)")
    op.execute("ALTER TABLE external_systems ALTER COLUMN is_active DROP NOT NULL")
    op.execute("ALTER TABLE external_systems ALTER COLUMN is_active DROP DEFAULT")
    for table, column in _API_KEY_COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE INTEGER")
