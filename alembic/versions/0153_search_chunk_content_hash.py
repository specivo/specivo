"""Store a content hash on search chunks and make their index order deferrable.

Create Date: 2026-12-17
Revision ID: 0153
Revises: 0152

An edit of one section of a long wiki page used to delete every chunk of the
page and insert them again: every chunk was embedded again, and each deleted
embedding left a dead tuple in its model's HNSW index. Re-indexing now diffs
the new chunks against the stored ones and writes only those whose text
changed, matching by content hash:

- ``search_chunks.content_hash`` (``bytea``, SHA-256 of the UTF-8 text). It is
  added without a default, so the upgrade does not rewrite the table. Chunks
  written before it have NULL, and the next re-index of their source hashes
  their text instead; nothing is backfilled, since an ``UPDATE`` of every chunk
  would cost what this change saves.
- ``uq_search_chunk (source_id, chunk_index)`` becomes ``DEFERRABLE INITIALLY
  IMMEDIATE``: checked at the end of each statement rather than per row, so one
  ``UPDATE`` can shift or swap the indexes of chunks that moved within a page.
  The unique index is built again (one pass over ``search_chunks``; a few
  seconds per million chunks), under a lock that holds back chunk writes
  meanwhile.

Downgrade drops the column and makes the constraint immediate again.
"""

from __future__ import annotations

from alembic import op

revision = "0153"
down_revision = "0152"
branch_labels = None
depends_on = None


def _replace_unique(deferrable: str) -> None:
    op.execute(
        "ALTER TABLE search_chunks DROP CONSTRAINT uq_search_chunk,"
        f" ADD CONSTRAINT uq_search_chunk UNIQUE (source_id, chunk_index) {deferrable}"
    )


def upgrade() -> None:
    op.execute("ALTER TABLE search_chunks ADD COLUMN IF NOT EXISTS content_hash bytea")
    _replace_unique("DEFERRABLE INITIALLY IMMEDIATE")


def downgrade() -> None:
    _replace_unique("NOT DEFERRABLE")
    op.execute("ALTER TABLE search_chunks DROP COLUMN IF EXISTS content_hash")
