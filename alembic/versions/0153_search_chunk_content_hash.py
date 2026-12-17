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
  written before it have NULL: the next re-index of their source hashes their
  text and stores the hash. Nothing is backfilled, since an ``UPDATE`` of every
  chunk would cost what this change saves.
- ``uq_search_chunk (source_id, chunk_index)`` becomes ``DEFERRABLE INITIALLY
  IMMEDIATE``: checked at the end of each statement rather than per row, so one
  ``UPDATE`` can shift or swap the indexes of chunks that moved within a page.
  The new unique index is built with ``CREATE UNIQUE INDEX CONCURRENTLY``
  (one pass over ``search_chunks``, a few seconds per million chunks; searches
  and chunk writes go on meanwhile), then one short ``ALTER TABLE`` swaps the
  constraint onto it (``ADD CONSTRAINT ... USING INDEX``). That ``ALTER``
  waits for the statements running on ``search_chunks`` and holds new ones
  back only while it runs.

An upgrade interrupted during the build can be run again: an invalid index a
cancelled build left behind is dropped and built again, and a constraint that
is already deferrable is left alone.

Downgrade builds a plain unique index the same way, swaps the constraint back
onto it, and drops the column.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0153"
down_revision = "0152"
branch_labels = None
depends_on = None


_TABLE = "search_chunks"
_CONSTRAINT = "uq_search_chunk"


def _is_deferrable() -> bool | None:
    """Whether ``uq_search_chunk`` is deferrable; None when it does not exist."""
    return op.get_bind().scalar(
        text("SELECT condeferrable FROM pg_constraint WHERE conname = :name AND conrelid = to_regclass(:table)"),
        {"name": _CONSTRAINT, "table": _TABLE},
    )


def _is_invalid(name: str) -> bool:
    """Whether *name* is an index a cancelled concurrent build left invalid."""
    valid = op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
    )
    return valid is False


def _swap_unique(deferrable: bool) -> None:
    """Build the constraint's new unique index concurrently, then move the constraint onto it."""
    if _is_deferrable() is deferrable:
        return
    index = f"{_CONSTRAINT}_{'deferrable' if deferrable else 'immediate'}"
    with op.get_context().autocommit_block():
        if _is_invalid(index):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index}")
        op.execute(f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {index} ON {_TABLE} (source_id, chunk_index)")
    mode = "DEFERRABLE INITIALLY IMMEDIATE" if deferrable else "NOT DEFERRABLE"
    # Renames the index to the constraint's name.
    op.execute(
        f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT},"
        f" ADD CONSTRAINT {_CONSTRAINT} UNIQUE USING INDEX {index} {mode}"
    )


def upgrade() -> None:
    op.execute("ALTER TABLE search_chunks ADD COLUMN IF NOT EXISTS content_hash bytea")
    _swap_unique(deferrable=True)


def downgrade() -> None:
    _swap_unique(deferrable=False)
    op.execute("ALTER TABLE search_chunks DROP COLUMN IF EXISTS content_hash")
