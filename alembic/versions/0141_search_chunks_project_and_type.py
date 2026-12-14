"""Search chunks carry their project and source type.

Create Date: 2026-12-14
Revision ID: 0141
Revises: 0140

``search_chunks`` gets ``project_id`` and ``source_type``, copies of its
``search_sources`` row. Keyword search filters chunks by type and project (a
project's search, and one branch per full-text language) on the chunk itself,
before any join, and the comment search no longer joins every matching chunk
to its journal and issue just to learn its project.

The copies are kept by the existing ``trg_search_chunks_search_vector``
trigger, which already read the source's project for the chunk's language: it
now sets both columns from the source on every insert and on every content
update. Moving a source to another project (an issue moved, a decision moved)
rewrites its chunks' content in place to rebuild their vectors, so the copies
follow without another code path.

``ix_search_chunks_type_project_id`` (``source_type, project_id, id``) lets a
project's search walk that project's chunks of one type newest first.

Upgrade, on a large instance: the full-text GIN index is dropped before the
backfill and built again after it, since updating every row with the index in
place would add every lexeme of every chunk to it a second time. The backfill
runs in id batches inside the migration's transaction, which holds an
``ACCESS EXCLUSIVE`` lock on ``search_chunks``. All pending migrations run in
one transaction (``alembic/env.py``), so the lock is held until the whole
upgrade commits, not only while this migration runs: keyword, semantic and
hybrid search and content indexing wait until then. Budget roughly
one to two minutes per million chunks for the update and the two index builds.
The update leaves one dead row version per chunk; ``VACUUM (ANALYZE)
search_chunks`` afterwards gives the space back to the table.

Downgrade drops the index, the columns and restores the trigger function.
"""

import logging

from sqlalchemy import text

from alembic import context, op

revision = "0141"
down_revision = "0140"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

#: Chunk ids per backfill statement.
_BATCH = 50_000

_BACKFILL = """
    UPDATE search_chunks sc
    SET project_id = ss.project_id, source_type = ss.source_type
    FROM search_sources ss
    WHERE ss.id = sc.source_id {range}
"""

_TRIGGER_FUNCTION = """
    CREATE OR REPLACE FUNCTION search_chunks_search_vector_update() RETURNS trigger AS $$
    DECLARE
        v_project_id integer;
        v_source_type varchar(30);
    BEGIN
        SELECT project_id, source_type INTO v_project_id, v_source_type
        FROM search_sources WHERE id = NEW.source_id;
        NEW.project_id := v_project_id;
        NEW.source_type := v_source_type;
        NEW.search_vector :=
            to_tsvector(specivo_fts_config(v_project_id), specivo_fts_text(NEW.content)) ||
            specivo_fts_identifiers(NEW.content);
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public
"""

# As migration 0040 left it.
_OLD_TRIGGER_FUNCTION = """
    CREATE OR REPLACE FUNCTION search_chunks_search_vector_update() RETURNS trigger AS $$
    DECLARE
        v_project_id integer;
    BEGIN
        SELECT project_id INTO v_project_id FROM search_sources WHERE id = NEW.source_id;
        NEW.search_vector :=
            to_tsvector(specivo_fts_config(v_project_id), specivo_fts_text(NEW.content)) ||
            specivo_fts_identifiers(NEW.content);
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
"""


def _backfill() -> None:
    if context.is_offline_mode():
        op.execute(_BACKFILL.format(range=""))
        return
    conn = op.get_bind()
    low, high = conn.execute(text("SELECT COALESCE(min(id), 1) - 1, COALESCE(max(id), 0) FROM search_chunks")).one()
    statement = text(_BACKFILL.format(range="AND sc.id > :low AND sc.id <= :high"))
    done = 0
    while low < high:
        done += conn.execute(statement, {"low": low, "high": low + _BATCH}).rowcount
        low += _BATCH
    logger.info("search_chunks: project and source type copied to %s chunks", done)


def upgrade() -> None:
    op.execute("ALTER TABLE search_chunks ADD COLUMN project_id integer, ADD COLUMN source_type varchar(30)")
    op.execute(_TRIGGER_FUNCTION)
    op.execute("DROP INDEX IF EXISTS ix_search_chunks_fts")
    _backfill()
    # A chunk always has its source (foreign key, cascade), so no row is left NULL.
    op.execute("ALTER TABLE search_chunks ALTER COLUMN project_id SET NOT NULL, ALTER COLUMN source_type SET NOT NULL")
    op.execute("CREATE INDEX ix_search_chunks_fts ON search_chunks USING gin (search_vector)")
    op.execute("CREATE INDEX ix_search_chunks_type_project_id ON search_chunks (source_type, project_id, id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_search_chunks_type_project_id")
    op.execute(_OLD_TRIGGER_FUNCTION)
    op.execute("ALTER TABLE search_chunks DROP COLUMN source_type, DROP COLUMN project_id")
