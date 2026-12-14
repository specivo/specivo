"""Chunk embeddings carry their chunk's project.

Create Date: 2026-12-14
Revision ID: 0147
Revises: 0146

``chunk_embeddings`` gets ``project_id``, a copy of its ``search_chunks``
row's (itself a copy of the search source's, migration 0141). Semantic search
filters the HNSW index scan by the reader's projects with it, so pgvector's
iterative scan skips other projects' vectors inside the index instead of
ranking the whole instance first and throwing most of it away. It is a
prefilter only: every hit is still checked against its live owner.

The copy is always derived from the chunk, by three triggers:

- ``trg_chunk_embeddings_project`` (``BEFORE INSERT`` on the partitioned
  table, so on every partition, those created later included) and
  ``trg_chunk_embeddings_project_update`` (``BEFORE UPDATE OF project_id``)
  set it from the chunk, whatever the writer gives. The chunk is read
  ``FOR SHARE``: an embedding written while its chunk moves waits for the move
  to commit and takes the new project, so the copy cannot go stale.
- ``trg_search_chunks_embedding_project`` (``AFTER UPDATE`` on
  ``search_chunks``, once per statement, with transition tables) moves the
  embeddings of the chunks whose project changed in one set-based update. A
  source moved to another project rewrites its chunks
  (``search_index_service._rescope_sources``), which changes their project
  through ``trg_search_chunks_search_vector``. Each moved embedding is a new
  row version, so it is inserted into the model's HNSW index again: moving a
  project's worth of embeddings costs about as much as embedding them.

``ix_chunk_embeddings_project_id`` (a partitioned index, so on every
partition) serves the exact ranking of a reader with few chunks and the capped
count that chooses it.

Upgrade, on a large instance: every embedding row is rewritten. Each model's
HNSW index is dropped before its partition is filled and built again after, as
one bulk build is far quicker than inserting every rewritten row into the
graph a second time. The fill runs in chunk-id batches inside the migration's
transaction, which holds ``ACCESS EXCLUSIVE`` on the vector tables until the
whole upgrade commits: semantic and hybrid search, embedding writes and,
since ``search_chunks`` is locked against writes too (``SHARE``), content
indexing wait until then. The copy is quick (300,000 embeddings in under 2 seconds on a
test instance, well under a minute per million); the time goes into the HNSW
builds, as long as building the index for a new model: about 4 minutes for
those 300,000 384-dimension vectors at 256 MB of ``maintenance_work_mem``,
where the graph no longer fits, and growing faster than linearly past that. Run ``VACUUM (ANALYZE)
chunk_embeddings`` afterwards to give back the space of the old row versions.

Downgrade drops the triggers, their functions, the index and the column.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

from alembic import context, op

revision = "0147"
down_revision = "0146"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

#: Chunk ids per backfill statement.
_BATCH = 50_000
#: Memory for each HNSW rebuild (transaction-local), as migration 0115 builds them: no parallel
#: workers, whose shared memory segment would not fit a container's default ``/dev/shm``.
_INDEX_BUILD_MEMORY = "256MB"

_FILL_FUNCTION = """
    CREATE OR REPLACE FUNCTION chunk_embeddings_project_fill() RETURNS trigger AS $$
    BEGIN
        SELECT project_id INTO NEW.project_id FROM search_chunks WHERE id = NEW.chunk_id FOR SHARE;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public
"""

_FOLLOW_FUNCTION = """
    CREATE OR REPLACE FUNCTION search_chunks_embedding_project() RETURNS trigger AS $$
    BEGIN
        UPDATE chunk_embeddings ce SET project_id = moved.project_id
        FROM (
            SELECT n.id, n.project_id FROM new_chunks n JOIN old_chunks o ON o.id = n.id
            WHERE n.project_id IS DISTINCT FROM o.project_id
        ) moved
        WHERE ce.chunk_id = moved.id AND ce.project_id IS DISTINCT FROM moved.project_id;
        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public
"""

_BACKFILL = """
    UPDATE {table} ce SET project_id = sc.project_id
    FROM search_chunks sc
    WHERE sc.id = ce.chunk_id {range}
"""


def _quoted(name: str) -> str:
    """*name*, read from the catalog, as a quoted identifier."""
    return op.get_bind().dialect.identifier_preparer.quote_identifier(name)


def _partitions() -> list[tuple[int, str]]:
    """``(oid, name)`` of each partition of ``chunk_embeddings``."""
    rows = op.get_bind().execute(
        text(
            "SELECT c.oid, c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = 'chunk_embeddings'::regclass ORDER BY c.relname"
        )
    )
    return [(int(oid), str(name)) for oid, name in rows]


def _hnsw_indexes(partition: int) -> list[tuple[str, str]]:
    """``(name, definition)`` of the HNSW indexes on the partition whose oid is *partition*."""
    rows = op.get_bind().execute(
        text(
            "SELECT ic.relname, pg_get_indexdef(ix.indexrelid) FROM pg_index ix"
            " JOIN pg_class ic ON ic.oid = ix.indexrelid JOIN pg_am am ON am.oid = ic.relam"
            " WHERE ix.indrelid = CAST(:partition AS oid) AND am.amname = 'hnsw'"
        ),
        {"partition": partition},
    )
    return [(str(name), str(definition)) for name, definition in rows]


def _fill(partition: str) -> int:
    conn = op.get_bind()
    table = _quoted(partition)
    low, high = conn.execute(
        text(f"SELECT COALESCE(min(chunk_id), 1) - 1, COALESCE(max(chunk_id), 0) FROM {table}")  # noqa: S608
    ).one()
    statement = text(_BACKFILL.format(table=table, range="AND ce.chunk_id > :low AND ce.chunk_id <= :high"))
    done = 0
    while low < high:
        done += conn.execute(statement, {"low": low, "high": low + _BATCH}).rowcount
        low += _BATCH
    return done


def _backfill() -> None:
    if context.is_offline_mode():
        op.execute(_BACKFILL.format(table="chunk_embeddings", range=""))
        return
    op.execute(f"SET LOCAL maintenance_work_mem = '{_INDEX_BUILD_MEMORY}'")
    op.execute("SET LOCAL max_parallel_maintenance_workers = 0")
    for oid, partition in _partitions():
        indexes = _hnsw_indexes(oid)
        for name, _definition in indexes:
            op.execute(f"DROP INDEX {_quoted(name)}")
        done = _fill(partition)
        for _name, definition in indexes:
            op.execute(definition)
        logger.info("%s: project copied to %s embeddings, %d vector index(es) rebuilt", partition, done, len(indexes))


def upgrade() -> None:
    # No chunk may change project while the copies are taken (the triggers come last).
    op.execute("LOCK TABLE search_chunks IN SHARE MODE")
    op.execute("ALTER TABLE chunk_embeddings ADD COLUMN project_id integer")
    _backfill()
    # An embedding always has its chunk (foreign key, cascade), and a chunk its project.
    op.execute("ALTER TABLE chunk_embeddings ALTER COLUMN project_id SET NOT NULL")
    op.execute("CREATE INDEX ix_chunk_embeddings_project_id ON chunk_embeddings (project_id)")
    op.execute(_FILL_FUNCTION)
    op.execute(
        "CREATE TRIGGER trg_chunk_embeddings_project BEFORE INSERT ON chunk_embeddings"
        " FOR EACH ROW EXECUTE FUNCTION chunk_embeddings_project_fill()"
    )
    op.execute(
        "CREATE TRIGGER trg_chunk_embeddings_project_update BEFORE UPDATE OF project_id ON chunk_embeddings"
        " FOR EACH ROW EXECUTE FUNCTION chunk_embeddings_project_fill()"
    )
    op.execute(_FOLLOW_FUNCTION)
    op.execute(
        "CREATE TRIGGER trg_search_chunks_embedding_project AFTER UPDATE ON search_chunks"
        " REFERENCING OLD TABLE AS old_chunks NEW TABLE AS new_chunks"
        " FOR EACH STATEMENT EXECUTE FUNCTION search_chunks_embedding_project()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_search_chunks_embedding_project ON search_chunks")
    op.execute("DROP FUNCTION IF EXISTS search_chunks_embedding_project()")
    op.execute("DROP TRIGGER IF EXISTS trg_chunk_embeddings_project_update ON chunk_embeddings")
    op.execute("DROP TRIGGER IF EXISTS trg_chunk_embeddings_project ON chunk_embeddings")
    op.execute("DROP FUNCTION IF EXISTS chunk_embeddings_project_fill()")
    op.execute("DROP INDEX IF EXISTS ix_chunk_embeddings_project_id")
    op.execute("ALTER TABLE chunk_embeddings DROP COLUMN project_id")
