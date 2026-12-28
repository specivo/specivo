"""All SQL on the vector tables (``chunk_embeddings``, ``entity_vectors``), behind one module.

Every embedding model has its own list partition of each table and its own
HNSW index on the vector cast to the model's size (see
:mod:`specivo.core.vector_partitions`). Vectors are ``halfvec``. No other
module names these tables in SQL or imports their models
(:mod:`specivo.models.vectors`): an import-linter contract and
``tests/unit/test_vector_sql_boundary.py`` keep it that way, so the store can
later move to another database or a dedicated vector store by changing this
module alone.

Storage:

- :func:`ensure_model_storage` creates a model's partitions and indexes. The
  seed and the backfill call it through
  :func:`ensure_model_storage_with_retries` (tried again while a table lock is
  busy), the test fixtures directly: a fresh install has no model row when the
  migrations run. Idempotent and safe when two calls run at once.
- A model being built gets its partitions without indexes
  (``defer_index``), is backfilled, then :func:`build_model_indexes` builds
  them concurrently; :func:`model_indexes_valid` is part of the check before
  it is activated.
- :func:`drop_model_storage_concurrently` detaches them without blocking
  searches and drops them (the drop task); :func:`drop_model_storage`
  does it in the caller's transaction. One statement per table, never a
  row-by-row delete.

Chunks: :func:`nearest_sql` and :func:`scored_sql` build the statements search
ranks with, optionally limited to some projects (search applies visibility to
their rows in its own SQL); :func:`count_in_projects` tells search which of
the two to use, and :func:`count_in_scope` and :func:`count_matching_sql` whether
an exact round may run; :func:`nearest` runs the first; :func:`upsert`, :func:`upsert_many`,
:func:`delete_for_chunks`, :func:`lacks_embedding`, :func:`source_has_embedding`
and :func:`count_embeddings` cover writing and coverage. Each embedding
carries its chunk's ``project_id`` (set and moved by triggers, migration
0147), so the project limit is applied inside the index scan.

Document vectors: :func:`refresh_entity_vectors`, :func:`entity_neighbours`,
:func:`rescope_entity_vectors`, :func:`centred_to_root` (the context pack), and the two
rankings of the suggestion evaluation, in :mod:`specivo.search.vectors.documents`
(re-exported here). The store is this package: no module outside it names the
vector tables.

Model ids and sizes are put into SQL as integers (``int()``), never as text
from input: the index is only used when the query repeats its cast with the
size as a literal, and a literal model id prunes to the partition at plan time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import ColumnElement, delete, exists, func, literal, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import SEMANTIC_MAX_INDEX_CANDIDATES
from specivo.core.postgres_support import MIN_PGVECTOR_VERSION, parse_version
from specivo.core.sql_ids import id_in
from specivo.core.vector_partitions import (
    ModelVectorTable,
    VectorStorageBusyError,
    VectorStorageError,
    build_index_concurrently,
    check_dimensions,
    drop_partition,
    ensure_partition,
    index_validity,
    retire_partition,
    vector_cast,
)
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.models.vectors import ChunkEmbedding

logger = logging.getLogger(__name__)

__all__ = [
    "CHUNKS",
    "ENTITIES",
    "PARTITIONED_TABLES",
    "VectorStorageBusyError",
    "VectorStorageError",
    "analyze",
    "best_chunk_ranking",
    "build_model_indexes",
    "drop_model_indexes",
    "centred_to_root",
    "chunk_mean_ranking",
    "count_embeddings",
    "count_in_projects",
    "count_in_scope",
    "count_matching_sql",
    "delete_for_chunks",
    "ensure_model_storage",
    "ensure_model_storage_with_retries",
    "entity_items_after",
    "entity_neighbours",
    "largest_entity_kind",
    "nearest_issues",
    "lacks_embedding",
    "model_indexes_valid",
    "nearest",
    "nearest_sql",
    "prepare_index_scan",
    "refresh_entity_vectors",
    "rescope_entity_vectors",
    "drop_model_storage",
    "drop_model_storage_concurrently",
    "scored_sql",
    "source_has_embedding",
    "upsert",
]

# Content writers insert a search source, then its chunks; models are registered on their own.
CHUNKS = ModelVectorTable(
    "chunk_embeddings", "embedding", locks_first=("search_sources", "search_chunks", "embedding_models")
)
ENTITIES = ModelVectorTable("entity_vectors", "vector", locks_first=("search_sources", "embedding_models"))
_TABLES = (CHUNKS, ENTITIES)
#: The partitioned tables this module owns (one list partition per model, created and dropped here).
#: The partition registry names them as owned by this module, not managed by month.
PARTITIONED_TABLES: tuple[str, ...] = tuple(table.parent for table in _TABLES)

#: The centred cosine similarity of vectors *a* and *b* around the mean vector *m* (SQL, pgvector).
#: Callers pass ``vector`` (single precision) expressions: differences of ``halfvec`` lose digits.
CENTRED_COSINE_SQL = "1 - (({a} - {m}) <=> ({b} - {m}))"

#: Tuples an iterative index scan may visit at first (``hnsw.max_scan_tuples``, pgvector's default
#: 20,000): enough for the largest unfiltered candidate round. A scan filtered by project visits the
#: other projects' tuples too; search raises the limit for it in rounds (:func:`set_max_scan_tuples`).
MAX_SCAN_TUPLES = 4 * SEMANTIC_MAX_INDEX_CANDIDATES
#: The bound parameter holding the project ids of a limited ranking (:func:`nearest_sql`, :func:`scored_sql`).
PROJECTS_PARAM = "vector_projects"

# Whether the database's pgvector supports iterative index scans, read once per
# process by :func:`prepare_index_scan` (None until then).
_iterative_scan: bool | None = None


# ---------------------------------------------------------------------------
# Storage per model
# ---------------------------------------------------------------------------


async def ensure_model_storage(
    session: AsyncSession, model: EmbeddingModel, *, build_index: bool = True, defer_index: bool = False
) -> bool:
    """Create *model*'s partition and HNSW index in both vector tables where missing; True when any was created.

    Raises :class:`VectorStorageError` for a model pgvector cannot index
    (more than 4,000 dimensions), before anything is created: such a model
    would otherwise be searched by an exact scan of every vector. With
    *build_index* False (the seed, at every start), an index missing over
    existing rows is logged instead of built. With *defer_index* (a model
    being built) no index is built: :func:`build_model_indexes` does it after
    the backfill.
    """
    check_dimensions(model.dimensions)
    created = False
    for table in _TABLES:
        created |= await ensure_partition(
            session, table, model.id, model.dimensions, build_index=build_index, defer_index=defer_index
        )
    return created


async def build_model_indexes(engine: AsyncEngine, model: EmbeddingModel) -> list[str]:
    """Build *model*'s missing or invalid HNSW indexes concurrently (after a bulk load); the parents it built one on."""
    return [
        table.parent for table in _TABLES if await build_index_concurrently(engine, table, model.id, model.dimensions)
    ]


async def drop_model_indexes(session: AsyncSession, model_id: int) -> None:
    """Drop *model_id*'s HNSW indexes in the caller's transaction (a model nobody searches; rebuild)."""
    for table in _TABLES:
        await session.execute(text(f"DROP INDEX IF EXISTS {table.qualified_index(model_id)}"))


async def model_indexes_valid(session: AsyncSession, model_id: int) -> dict[str, bool]:
    """Per vector table, whether *model_id*'s index exists and is valid."""
    return {table.parent: bool(await index_validity(session, table, model_id)) for table in _TABLES}


#: How often :func:`ensure_model_storage_with_retries` tries, and its first pause (doubled after each try).
STORAGE_ATTEMPTS = 6
STORAGE_FIRST_PAUSE_SECONDS = 2.0
_sleep = asyncio.sleep


async def ensure_model_storage_with_retries(
    session: AsyncSession, model: EmbeddingModel, *, build_index: bool = True, defer_index: bool = False
) -> bool:
    """:func:`ensure_model_storage`, tried again with growing pauses while a table lock stays busy.

    Each try waits ``LOCK_TIMEOUT`` for the locks it needs and runs in a
    savepoint, so a busy try leaves the caller's transaction usable. Up to
    :data:`STORAGE_ATTEMPTS` tries, pausing 2, 4, 8... seconds between them
    (about a minute and a half with the waits); then
    :class:`VectorStorageBusyError`. For the seed and the backfill, which
    would otherwise fail their whole run on a moment of heavy writing.
    """
    pause = STORAGE_FIRST_PAUSE_SECONDS
    for attempt in range(1, STORAGE_ATTEMPTS + 1):
        try:
            async with session.begin_nested():
                return await ensure_model_storage(session, model, build_index=build_index, defer_index=defer_index)
        except VectorStorageBusyError:
            if attempt == STORAGE_ATTEMPTS:
                raise
            logger.warning(
                "Vector storage of model %s is busy (try %d of %d); trying again in %.0f s",
                model.name,
                attempt,
                STORAGE_ATTEMPTS,
                pause,
            )
            await _sleep(pause)
            pause *= 2
    raise AssertionError("unreachable")  # pragma: no cover


async def drop_model_storage(session: AsyncSession, model_id: int) -> bool:
    """Detach and drop the partitions holding *model_id*'s vectors in the caller's transaction; True when any existed.

    Takes ``ACCESS EXCLUSIVE`` on each parent until the transaction ends, so
    searches queue behind it: for tests and for a database nobody else uses.
    A model is dropped with :func:`drop_model_storage_concurrently`.
    """
    dropped = False
    for table in _TABLES:
        dropped |= await drop_partition(session, table, model_id)
    return dropped


async def drop_model_storage_concurrently(engine: AsyncEngine, model_id: int) -> list[str]:
    """Detach concurrently and drop the partitions holding *model_id*'s vectors; the parents it dropped one of.

    Outside any transaction, on connections of *engine*
    (:func:`specivo.core.vector_partitions.retire_partition`): searches and
    writes carry on. Raises :class:`VectorStorageBusyError` when a lock stayed
    busy; calling again picks up where it stopped.
    """
    return [table.parent for table in _TABLES if await retire_partition(engine, table, model_id)]


# ---------------------------------------------------------------------------
# Chunk embeddings: ranking
# ---------------------------------------------------------------------------


async def prepare_index_scan(session: AsyncSession) -> bool:
    """Set up this transaction for HNSW index scans; False when the database's pgvector cannot do them.

    Needs pgvector 0.8 or later: its iterative scans let one index scan
    return more rows than ``hnsw.ef_search``, which the candidate rounds of
    semantic search rely on. The settings are transaction-local.
    """
    global _iterative_scan
    if _iterative_scan is None:
        version = await session.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
        _iterative_scan = version is not None and parse_version(version) >= MIN_PGVECTOR_VERSION
        if not _iterative_scan:
            logger.warning(
                "pgvector %s does not support iterative index scans (0.8 or later needed); "
                "semantic search ranks every embedding without the vector index",
                version,
            )
    if not _iterative_scan:
        return False
    await session.execute(
        text(
            "SELECT set_config('hnsw.ef_search', :ef_search, true), "
            "set_config('hnsw.iterative_scan', 'relaxed_order', true)"
        ),
        {"ef_search": str(get_settings().search_hnsw_ef_search)},
    )
    await set_max_scan_tuples(session, MAX_SCAN_TUPLES)
    return True


#: Memory an iterative HNSW scan keeps per visited tuple, with a margin of two
#: (about 230 bytes measured on pgvector 1.0).
SCAN_BYTES_PER_TUPLE = 512

#: The largest ``hnsw.scan_mem_multiplier`` pgvector accepts.
_MAX_SCAN_MEM_MULTIPLIER = 1000

_SET_SCAN_LIMITS = text(
    "SELECT set_config('hnsw.max_scan_tuples', CAST(s.tuples AS text), true),"
    " set_config('hnsw.scan_mem_multiplier', CAST(CAST(LEAST(CAST(:max_multiplier AS integer), GREATEST(1, CEIL("
    "s.tuples * CAST(:per_tuple AS numeric) / pg_size_bytes(current_setting('work_mem'))))) AS integer) AS text), true)"
    " FROM (SELECT CAST(:max_scan AS bigint) AS tuples) s"
)


async def set_max_scan_tuples(session: AsyncSession, tuples: int) -> None:
    """Let the iterative index scans of this transaction visit up to *tuples* tuples.

    An iterative scan also stops once its memory reaches ``work_mem`` times
    ``hnsw.scan_mem_multiplier``; the multiplier is raised with the tuples so
    that ``hnsw.max_scan_tuples`` is the limit reached first. Both settings
    are transaction-local.
    """
    await session.execute(
        _SET_SCAN_LIMITS,
        {"max_scan": tuples, "per_tuple": SCAN_BYTES_PER_TUPLE, "max_multiplier": _MAX_SCAN_MEM_MULTIPLIER},
    )


def nearest_sql(model: EmbeddingModel, *, by_project: bool = False) -> str:
    """``SELECT chunk_id, score``: the ``:candidates`` chunks closest to ``:query_vector``, through the model's index.

    The distance repeats the index's expression (the vector cast to the
    model's size), so the planner scans the HNSW index of the model's
    partition. With ``hnsw.iterative_scan = relaxed_order`` the rows may come
    slightly out of order; callers sort by ``score``.

    With *by_project*, only chunks of the projects in ``:vector_projects``:
    the iterative scan applies the condition while it walks the graph and goes
    on until it has the candidates or reaches ``hnsw.max_scan_tuples``. The
    condition is written ``project_id + 0`` so the planner neither estimates
    it from the project statistics nor reads ``ix_chunk_embeddings_project_id``
    for it: it keeps the HNSW index whatever share of the rows the projects
    hold. Readers whose projects hold few rows are ranked exactly instead
    (:func:`scored_sql`), chosen by the caller from a capped count. On a
    partition of fewer than about 60,000 rows the planner may still prefer a
    sequential scan and a sort here: an exact ranking, of a partition that small.
    """
    dims = check_dimensions(model.dimensions)
    distance = f"{vector_cast('ce.embedding', dims)} <=> CAST(:query_vector AS halfvec({dims}))"
    projects = f"AND (ce.project_id + 0) = ANY(:{PROJECTS_PARAM})" if by_project else ""
    return f"""SELECT ce.chunk_id, (1 - ({distance})) AS score
                FROM chunk_embeddings ce
                WHERE ce.model_id = {int(model.id)} {projects}
                ORDER BY {distance}
                LIMIT :candidates"""  # noqa: S608 - integers only


def scored_sql(model: EmbeddingModel, *, by_project: bool = False, chunks_in: str | None = None) -> str:
    """``SELECT chunk_id, score`` for every chunk the model embedded, scored against ``:query_vector`` exactly.

    For a caller that narrows the chunks first (a reader with few chunks,
    where an index scan would read past too many it cannot show), and for
    counts. With *by_project*, only the chunks of the projects in
    ``:vector_projects``, read through ``ix_chunk_embeddings_project_id``.
    With *chunks_in* (a ``SELECT`` of chunk ids, the caller's prefilter), only
    those chunks: each is looked up by its key, so the cost follows their
    number, not the model's.
    """
    projects = f"AND ce.project_id = ANY(:{PROJECTS_PARAM})" if by_project else ""
    chunks = f"AND ce.chunk_id IN ({chunks_in})" if chunks_in is not None else ""
    return f"""SELECT ce.chunk_id, (1 - (ce.embedding <=> CAST(:query_vector AS halfvec))) AS score
                FROM chunk_embeddings ce
                WHERE ce.model_id = {int(model.id)} {projects} {chunks}"""  # noqa: S608 - integers and the caller's SQL


async def count_in_projects(session: AsyncSession, model_id: int, project_ids: Sequence[int], cap: int) -> int:
    """How many chunks of *project_ids* the model embedded, counted up to *cap* (an index scan that long at most)."""
    if not project_ids:
        return 0
    capped = (
        select(literal(1))
        .select_from(ChunkEmbedding)
        .where(ChunkEmbedding.model_id == model_id, id_in(ChunkEmbedding.project_id, project_ids))
        .limit(cap)
        .subquery()
    )
    return int((await session.execute(select(func.count()).select_from(capped))).scalar_one())


def count_matching_sql(
    model_id: int,
    project_ids: Sequence[int] | None,
    chunks_in: str,
    params: dict[str, Any],
    cap: int,
) -> tuple[str, dict[str, Any]]:
    """The statement counting the chunks *chunks_in* selects that the model embedded (in *project_ids*), up to *cap*.

    Returns the SQL and its parameters (*params*, which bind *chunks_in*, plus
    the cap and projects). *chunks_in* is a ``SELECT`` of chunk ids (a
    search's prefilter) that can be as costly as the search's filters, so the
    caller runs it under the search's time limit.
    """
    projects = f"AND ce.project_id = ANY(:{PROJECTS_PARAM})" if project_ids is not None else ""
    bound = {**params, "count_cap": cap}
    if project_ids is not None:
        bound[PROJECTS_PARAM] = list(project_ids)
    sql = f"""SELECT count(*) FROM (
                SELECT 1 FROM chunk_embeddings ce
                WHERE ce.model_id = {int(model_id)} {projects} AND ce.chunk_id IN ({chunks_in})
                LIMIT :count_cap
            ) capped"""  # noqa: S608 - integers and the caller's SQL
    return sql, bound


async def count_in_scope(session: AsyncSession, model_id: int, project_ids: Sequence[int] | None, cap: int) -> int:
    """How many chunks the model embedded in *project_ids* (None: in every project), up to *cap*.

    For every project, the planner's row estimate of the model's partition
    (``pg_class.reltuples``, kept by autovacuum) when it has one: counting a
    large partition up to *cap* would read *cap* rows of vectors.
    """
    if project_ids is not None:
        return await count_in_projects(session, model_id, project_ids, cap)
    estimate = await session.scalar(
        text("SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(:partition)"),
        {"partition": CHUNKS.partition(model_id)},
    )
    if estimate is not None and estimate >= 0:
        return min(int(estimate), cap)
    capped = select(literal(1)).select_from(ChunkEmbedding).where(ChunkEmbedding.model_id == model_id).limit(cap)
    return int((await session.execute(select(func.count()).select_from(capped.subquery()))).scalar_one())


async def nearest(
    session: AsyncSession, model: EmbeddingModel, query_vector: Sequence[float], limit: int
) -> list[tuple[int, float]]:
    """The *limit* chunks closest to *query_vector* by the model's index, as ``(chunk_id, score)``, best first."""
    await prepare_index_scan(session)
    literal_vector = "[" + ",".join(str(float(v)) for v in query_vector) + "]"
    rows = await session.execute(
        text(f"SELECT chunk_id, score FROM ({nearest_sql(model)}) n ORDER BY score DESC, chunk_id"),  # noqa: S608
        {"query_vector": literal_vector, "candidates": limit},
    )
    return [(int(chunk_id), float(score)) for chunk_id, score in rows]


# ---------------------------------------------------------------------------
# Chunk embeddings: writing and coverage
# ---------------------------------------------------------------------------


async def upsert(
    session: AsyncSession, model_id: int, chunk_id: int, vector: Sequence[float], *, replace: bool = False
) -> None:
    """Store a chunk's embedding; an existing one is kept, or replaced with *replace*.

    *vector* must have the model's size (the caller holds the model): the
    index's cast would refuse any other, aborting the transaction.
    """
    await upsert_many(session, model_id, [(chunk_id, vector)], replace=replace)


async def upsert_many(
    session: AsyncSession, model_id: int, rows: Sequence[tuple[int, Sequence[float]]], *, replace: bool = False
) -> None:
    """Store the embeddings of several chunks in one statement; see :func:`upsert`."""
    if not rows:
        return
    stmt = pg_insert(ChunkEmbedding).values(
        [{"chunk_id": chunk_id, "model_id": model_id, "embedding": list(vector)} for chunk_id, vector in rows]
    )
    if replace:
        stmt = stmt.on_conflict_do_update(
            index_elements=["chunk_id", "model_id"],
            set_={"embedding": stmt.excluded.embedding, "updated_at": func.now()},
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=["chunk_id", "model_id"])
    await session.execute(stmt)


async def delete_for_chunks(session: AsyncSession, chunk_ids: Iterable[int], model_id: int | None = None) -> int:
    """Delete the embeddings of *chunk_ids* (of every model, or of *model_id*); the number deleted.

    Deleting a chunk cascades to its embeddings already; this is for a store
    without foreign keys, and for dropping one model's vectors of some chunks.
    """
    ids = sorted(set(chunk_ids))
    if not ids:
        return 0
    stmt = delete(ChunkEmbedding).where(id_in(ChunkEmbedding.chunk_id, ids))
    if model_id is not None:
        stmt = stmt.where(ChunkEmbedding.model_id == model_id)
    result = await session.execute(stmt.execution_options(synchronize_session=False))
    return int(getattr(result, "rowcount", 0) or 0)


def lacks_embedding(model_id: int) -> ColumnElement[bool]:
    """``WHERE`` clause on ``search_chunks``: the chunk has no embedding by *model_id*."""
    return ~exists(
        select(literal(1)).where(ChunkEmbedding.chunk_id == SearchChunk.id, ChunkEmbedding.model_id == model_id)
    )


def source_has_embedding(model_id: int) -> ColumnElement[bool]:
    """``WHERE`` clause on ``search_sources``: a chunk of the source has an embedding by *model_id*."""
    return exists(
        select(literal(1))
        .select_from(ChunkEmbedding)
        .join(SearchChunk, SearchChunk.id == ChunkEmbedding.chunk_id)
        .where(SearchChunk.source_id == SearchSource.id, ChunkEmbedding.model_id == model_id)
    )


async def analyze(session: AsyncSession, *, unless_analyzed: bool = False) -> list[str]:
    """Refresh the planner statistics of both vector tables; the tables analyzed.

    Autovacuum analyzes the partitions but never a partitioned parent, whose
    statistics feed the join estimates of every query on it: the daily
    ``analyze_vector_tables`` task and the backfill call this. With
    *unless_analyzed* (the seed, at every start), only a parent that has no
    statistics yet: a fresh install, or one whose tables were still empty.
    """
    analyzed: list[str] = []
    for table in _TABLES:
        if unless_analyzed and await _has_statistics(session, table.parent):
            continue
        await session.execute(text(f"ANALYZE {table.parent}"))
        analyzed.append(table.parent)
    return analyzed


async def _has_statistics(session: AsyncSession, parent: str) -> bool:
    """Whether *parent* has statistics of its own (``pg_stats`` rows of the whole hierarchy)."""
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_stats WHERE schemaname = current_schema()"
                " AND tablename = :parent AND inherited)"
            ),
            {"parent": parent},
        )
    )


async def count_embeddings(session: AsyncSession, model_id: int) -> int:
    """How many chunks *model_id* has embedded."""
    stmt = select(func.count()).select_from(ChunkEmbedding).where(ChunkEmbedding.model_id == model_id)
    return int((await session.execute(stmt)).scalar_one())


# Document vectors (suggested links): :mod:`specivo.search.vectors.documents`, part of this store.
from specivo.search.vectors.documents import (  # noqa: E402 - it builds on the names above
    best_chunk_ranking,
    centred_to_root,
    chunk_mean_ranking,
    entity_items_after,
    entity_neighbours,
    largest_entity_kind,
    nearest_issues,
    refresh_entity_vectors,
    rescope_entity_vectors,
)
