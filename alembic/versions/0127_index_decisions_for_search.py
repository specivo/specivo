"""Index the decisions that already exist for search.

Create Date: 2026-12-05
Revision ID: 0127
Revises: 0126

Decisions became a search source type (``decision``). From now on a decision
is indexed when it is recorded, edited or deleted; this migration indexes the
ones recorded before: one ``search_sources`` row per decision and one chunk
holding its title, statement and rationale, a blank line apart (as
``ChunkingService.chunk_decision`` writes it). The chunk trigger fills the
full-text vector, so keyword search finds them at once. Embeddings for
semantic search follow from ``make backfill-embeddings`` (or the next edit of
each decision) on an instance with an embedding model.

The downgrade removes every ``decision`` source with its chunks and
embeddings (the code before this revision does not know the type).
"""

from __future__ import annotations

from alembic import op

revision = "0127"
down_revision = "0126"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO search_sources (source_type, entity_id, project_id)
        SELECT 'decision', d.id, d.project_id FROM decisions d
        ON CONFLICT (source_type, entity_id) DO NOTHING
        """
    )
    op.execute(
        r"""
        INSERT INTO search_chunks (source_id, chunk_index, content, metadata_json)
        SELECT ss.id,
               0,
               concat_ws(E'\n\n', NULLIF(d.title, ''), NULLIF(d.statement, ''), NULLIF(d.rationale, '')),
               jsonb_build_object('source_type', 'decision', 'entity_id', d.id, 'project_id', d.project_id)
        FROM decisions d
        JOIN search_sources ss ON ss.source_type = 'decision' AND ss.entity_id = d.id
        WHERE NOT EXISTS (SELECT 1 FROM search_chunks sc WHERE sc.source_id = ss.id)
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM search_sources WHERE source_type = 'decision'")
