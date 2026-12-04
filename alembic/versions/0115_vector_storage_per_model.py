"""Vector storage per embedding model: list partitions, halfvec, one HNSW index per model.

Create Date: 2026-12-04
Revision ID: 0115
Revises: 0114

``chunk_embeddings`` and ``entity_vectors`` become ``PARTITION BY LIST
(model_id)`` with one partition per ``embedding_models`` row
(``<table>_m<id>``) and ``halfvec`` vectors:

- ``chunk_embeddings``: primary key ``(chunk_id, model_id)``, no surrogate id;
  foreign keys to ``search_chunks`` and ``embedding_models`` with cascade.
- ``entity_vectors``: primary key ``(search_source_id, model_id)``, no
  surrogate id; ``project_id`` and ``source_type`` copied from the search
  source, with an index on them for the neighbour queries.

Each partition has an HNSW index on ``(<vector>::halfvec(<dimensions>))
halfvec_cosine_ops`` (``ix_<table>_m<id>_hnsw``), built after its rows are
copied, with a raised ``maintenance_work_mem`` and no parallel workers
(transaction-local; see :data:`_INDEX_BUILD_MEMORY`). The names
are the ones :mod:`specivo.core.vector_partitions` uses for models registered
later. Rows are copied with a cast; nothing is embedded again. A stored vector
whose size is not its model's (no search could use it) is left out and counted
in the log. The old tables, ``ix_chunk_embeddings_hnsw_384`` and the
``st_chunk_embeddings_vector_dims`` statistics object are dropped.

A fresh install has no model row here: the seed creates the storage of the
model it registers.

The downgrade copies the rows back into unpartitioned ``vector`` tables with
surrogate ids, and recreates the 0038 index on 384-dimension vectors and its
statistics object. It is lossy in the last bits: ``halfvec`` keeps 16-bit
floats, so the vectors come back rounded.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

from alembic import op

revision = "0115"
down_revision = "0114"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

#: The largest halfvec pgvector indexes with HNSW (``specivo.core.vector_partitions``).
_MAX_INDEXED_DIMENSIONS = 4000
#: Memory for each index build, in the server process: the build runs without parallel workers,
#: whose shared memory segment is as large as this and does not fit the 64 MB ``/dev/shm`` a
#: Docker container gets by default (the build would fail with "could not resize shared memory").
_INDEX_BUILD_MEMORY = "256MB"
_OLD = "_0115"
# Constraint names are given: PostgreSQL would pick "..._fkey1" for a new table while the
# renamed old one still holds "..._fkey".

_CHUNKS_SQL = """
CREATE TABLE chunk_embeddings (
    chunk_id BIGINT NOT NULL
        CONSTRAINT chunk_embeddings_chunk_id_fkey REFERENCES search_chunks (id) ON DELETE CASCADE,
    model_id INTEGER NOT NULL
        CONSTRAINT chunk_embeddings_model_id_fkey REFERENCES embedding_models (id) ON DELETE CASCADE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    embedding HALFVEC NOT NULL,
    CONSTRAINT chunk_embeddings_pkey PRIMARY KEY (chunk_id, model_id)
) PARTITION BY LIST (model_id)
"""

_ENTITIES_SQL = """
CREATE TABLE entity_vectors (
    search_source_id INTEGER NOT NULL
        CONSTRAINT entity_vectors_search_source_id_fkey REFERENCES search_sources (id) ON DELETE CASCADE,
    model_id INTEGER NOT NULL
        CONSTRAINT entity_vectors_model_id_fkey REFERENCES embedding_models (id) ON DELETE CASCADE,
    project_id INTEGER NOT NULL,
    source_type VARCHAR(30) NOT NULL,
    vector HALFVEC NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT entity_vectors_pkey PRIMARY KEY (search_source_id, model_id)
) PARTITION BY LIST (model_id)
"""

#: Per table: the column holding the vector, the copy of one model's rows (``{old}``, ``{id}``, ``{dims}``).
_COPY = {
    "chunk_embeddings": (
        "embedding",
        "INSERT INTO chunk_embeddings_m{id} (chunk_id, model_id, created_at, updated_at, embedding)"
        " SELECT chunk_id, model_id, created_at, updated_at, embedding::halfvec FROM {old}"
        " WHERE model_id = {id} AND vector_dims(embedding) = {dims} ORDER BY chunk_id",
    ),
    "entity_vectors": (
        "vector",
        "INSERT INTO entity_vectors_m{id} (search_source_id, model_id, project_id, source_type, vector, updated_at)"
        " SELECT ev.search_source_id, ev.model_id, ss.project_id, ss.source_type, ev.vector::halfvec, ev.updated_at"
        " FROM {old} ev JOIN search_sources ss ON ss.id = ev.search_source_id"
        " WHERE ev.model_id = {id} AND vector_dims(ev.vector) = {dims} ORDER BY ev.search_source_id",
    ),
}


def _models() -> list[tuple[int, int]]:
    rows = op.get_bind().execute(text("SELECT id, dimensions FROM embedding_models ORDER BY id")).all()
    for model_id, dims in rows:
        if not 1 <= dims <= _MAX_INDEXED_DIMENSIONS:
            raise RuntimeError(
                f"embedding model {model_id} has {dims} dimensions; pgvector indexes 1 to "
                f"{_MAX_INDEXED_DIMENSIONS}. Delete the model (DELETE /admin/embedding-models/{model_id}/) first."
            )
    return [(int(model_id), int(dims)) for model_id, dims in rows]


def _set_index_memory() -> None:
    op.execute(f"SET LOCAL maintenance_work_mem = '{_INDEX_BUILD_MEMORY}'")
    op.execute("SET LOCAL max_parallel_maintenance_workers = 0")


def _rename_old(table: str) -> str:
    """Move *table* and its primary key index out of the way; the old name."""
    old = table + _OLD
    op.execute(f"ALTER TABLE {table} RENAME TO {old}")
    op.execute(f"ALTER INDEX {table}_pkey RENAME TO {old}_pkey")
    return old


def _fill_partitions(table: str, old: str, models: list[tuple[int, int]]) -> None:
    """One partition per model: created standalone, filled, attached (keys built in bulk), then indexed."""
    column, copy = _COPY[table]
    bind = op.get_bind()
    for model_id, dims in models:
        partition = f"{table}_m{model_id}"
        op.execute(f"CREATE TABLE {partition} (LIKE {table} INCLUDING DEFAULTS)")
        bind.execute(text(copy.format(old=old, id=model_id, dims=dims)))
        op.execute(f"ALTER TABLE {table} ATTACH PARTITION {partition} FOR VALUES IN ({model_id})")
        op.execute(
            f"CREATE INDEX ix_{table}_m{model_id}_hnsw ON {partition}"
            f" USING hnsw (({column}::halfvec({dims})) halfvec_cosine_ops)"
        )
    left_out = bind.execute(
        text(
            f"SELECT count(*) FROM {old} o JOIN embedding_models m ON m.id = o.model_id"  # noqa: S608
            f" WHERE vector_dims(o.{column}) <> m.dimensions"
        )
    ).scalar_one()
    if left_out:
        logger.warning("%s: left out %d vectors whose size is not their model's", table, left_out)


def upgrade() -> None:
    models = _models()
    _set_index_memory()
    op.execute("DROP STATISTICS IF EXISTS st_chunk_embeddings_vector_dims")
    op.execute("DROP INDEX IF EXISTS ix_chunk_embeddings_hnsw_384")

    old = _rename_old("chunk_embeddings")
    op.execute(_CHUNKS_SQL)
    _fill_partitions("chunk_embeddings", old, models)
    op.execute(f"DROP TABLE {old}")

    old = _rename_old("entity_vectors")
    op.execute(_ENTITIES_SQL)
    op.execute("CREATE INDEX ix_entity_vectors_project_type ON entity_vectors (project_id, source_type)")
    _fill_partitions("entity_vectors", old, models)
    op.execute(f"DROP TABLE {old}")

    op.execute("ANALYZE chunk_embeddings")
    op.execute("ANALYZE entity_vectors")


def downgrade() -> None:
    _set_index_memory()

    old = _rename_old("chunk_embeddings")
    op.execute(
        """
        CREATE TABLE chunk_embeddings (
            id BIGSERIAL PRIMARY KEY,
            chunk_id BIGINT NOT NULL
                CONSTRAINT chunk_embeddings_chunk_id_fkey REFERENCES search_chunks (id) ON DELETE CASCADE,
            model_id INTEGER NOT NULL
                CONSTRAINT chunk_embeddings_model_id_fkey REFERENCES embedding_models (id) ON DELETE CASCADE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            embedding VECTOR NOT NULL
        )
        """
    )
    op.execute(
        "INSERT INTO chunk_embeddings (chunk_id, model_id, created_at, updated_at, embedding)"  # noqa: S608
        f" SELECT chunk_id, model_id, created_at, updated_at, embedding::vector FROM {old}"
        " ORDER BY model_id, chunk_id"
    )
    op.execute(f"DROP TABLE {old}")
    op.execute("ALTER TABLE chunk_embeddings ADD CONSTRAINT uq_chunk_embedding UNIQUE (chunk_id, model_id)")
    op.execute("CREATE INDEX ix_chunk_embeddings_model_id ON chunk_embeddings (model_id)")
    op.execute(
        "CREATE INDEX ix_chunk_embeddings_hnsw_384 ON chunk_embeddings"
        " USING hnsw ((embedding::vector(384)) vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
        " WHERE vector_dims(embedding) = 384"
    )
    op.execute("CREATE STATISTICS st_chunk_embeddings_vector_dims ON (vector_dims(embedding)) FROM chunk_embeddings")

    old = _rename_old("entity_vectors")
    op.execute(
        """
        CREATE TABLE entity_vectors (
            id SERIAL PRIMARY KEY,
            search_source_id INTEGER NOT NULL
                CONSTRAINT entity_vectors_search_source_id_fkey REFERENCES search_sources (id) ON DELETE CASCADE,
            model_id INTEGER NOT NULL
                CONSTRAINT entity_vectors_model_id_fkey REFERENCES embedding_models (id) ON DELETE CASCADE,
            vector VECTOR NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "INSERT INTO entity_vectors (search_source_id, model_id, vector, updated_at)"  # noqa: S608
        f" SELECT search_source_id, model_id, vector::vector, updated_at FROM {old}"
        " ORDER BY model_id, search_source_id"
    )
    op.execute(f"DROP TABLE {old}")
    op.execute("CREATE UNIQUE INDEX uq_entity_vectors_source_model ON entity_vectors (search_source_id, model_id)")
    op.execute("CREATE INDEX ix_entity_vectors_model_id ON entity_vectors (model_id)")

    op.execute("ANALYZE chunk_embeddings")
    op.execute("ANALYZE entity_vectors")
