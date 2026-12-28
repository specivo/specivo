"""Document vectors of the vector store: one mean vector per issue and wiki page, and their neighbours.

Part of :mod:`specivo.search.vectors` (which re-exports every function here);
the same rules hold: model ids and sizes go into SQL as integers, and no other
module names the vector tables.

- :func:`refresh_entity_vectors` and :func:`rescope_entity_vectors` write them.
- :func:`entity_neighbours` ranks the nearest issues and pages of items for
  the suggested links: exactly while a project holds few vectors of a kind,
  through the model's HNSW index above the caller's threshold.
- :func:`nearest_issues` ranks a project's issues by a vector from elsewhere (a client's request).
- :func:`centred_to_root` (the context pack's similarity bonus), and the two
  rankings of the suggestion evaluation.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    ColumnElement,
    Float,
    Integer,
    String,
    and_,
    bindparam,
    cast,
    delete,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import SIMILAR_LINKS_MAX_PEERS
from specivo.core.sql_ids import id_in
from specivo.core.vector_partitions import vector_cast
from specivo.models.issue import Issue
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.models.vectors import ChunkEmbedding, EntityVector
from specivo.search.vectors import (
    CENTRED_COSINE_SQL,
    ENTITIES,
    MAX_SCAN_TUPLES,
    prepare_index_scan,
    set_max_scan_tuples,
    source_has_embedding,
)


async def refresh_entity_vectors(session: AsyncSession, model_id: int, scope: ColumnElement[bool]) -> set[int]:
    """Bring the document vectors of the search sources in *scope* in line with their chunks.

    A source with at least one chunk embedded by *model_id* gets the mean of
    those embeddings, L2-normalised, with its project and type; one without
    loses its vector. *scope* is a condition on ``search_sources``. Returns
    the ids of the sources whose vector was written, changed or removed.
    """
    mean = func.l2_normalize(func.avg(ChunkEmbedding.embedding), type_=HALFVEC())
    vectors = (
        select(SearchSource.id, literal(model_id, Integer), SearchSource.project_id, SearchSource.source_type, mean)
        .join(SearchChunk, SearchChunk.source_id == SearchSource.id)
        .join(ChunkEmbedding, (ChunkEmbedding.chunk_id == SearchChunk.id) & (ChunkEmbedding.model_id == model_id))
        .where(scope)
        .group_by(SearchSource.id)
    )
    insert = pg_insert(EntityVector).from_select(
        ["search_source_id", "model_id", "project_id", "source_type", "vector"], vectors
    )
    upserted = insert.on_conflict_do_update(
        index_elements=["search_source_id", "model_id"],
        set_={
            "vector": insert.excluded.vector,
            "project_id": insert.excluded.project_id,
            "source_type": insert.excluded.source_type,
            "updated_at": func.now(),
        },
        where=or_(
            EntityVector.vector.is_distinct_from(insert.excluded.vector),
            EntityVector.project_id.is_distinct_from(insert.excluded.project_id),
            EntityVector.source_type.is_distinct_from(insert.excluded.source_type),
        ),
    ).returning(EntityVector.search_source_id)
    changed = set((await session.execute(upserted)).scalars())

    stale = select(SearchSource.id).where(scope, ~source_has_embedding(model_id))
    removed = await session.execute(
        delete(EntityVector)
        .where(EntityVector.model_id == model_id, EntityVector.search_source_id.in_(stale))
        .returning(EntityVector.search_source_id)
        .execution_options(synchronize_session=False)
    )
    return changed | set(removed.scalars())


def rescope_entity_vectors(conn: Connection, source_ids: Sequence[int], project_id: int) -> None:
    """Move the document vectors of *source_ids* to *project_id*, with their search sources (sync, in a flush)."""
    if source_ids:
        conn.execute(
            update(EntityVector)
            .where(id_in(EntityVector.search_source_id, list(source_ids)), EntityVector.project_id != project_id)
            .values(project_id=project_id)
        )


# For each item of the scope, its nearest issues and, apart, its nearest pages
# in its own project, with the same model, ranked by cosine; each with its
# centred cosine around the project's mean vector (computed after the LIMIT, for
# the candidates only). Projects with fewer than :min_items vectors are left out.
# ``kind`` lists the (project, kind) groups this statement ranks: a project's
# issues and its pages may be ranked differently (exactly, or through the index).
_NEIGHBOURS_SQL = """
WITH enabled AS (
    SELECT project_id, CASE name WHEN 'issue_tracking' THEN 'issue' ELSE 'wiki_page' END AS source_type
    FROM enabled_modules
    WHERE name IN ('issue_tracking', 'wiki')
      AND project_id = ANY(CAST(:centre_projects AS integer[]))
), centre AS (
    SELECT ev.project_id, avg(ev.vector::vector) AS m
    FROM entity_vectors ev JOIN enabled USING (project_id, source_type)
    WHERE ev.model_id = {model_id}
    GROUP BY ev.project_id
    HAVING count(*) >= :min_items
)
SELECT ev1.source_type AS item_type, ss1.entity_id AS item_id, ev1.project_id AS project_id,
       kind.project_id AS other_project_id, nb.source_type AS other_type,
       ss2.entity_id AS other_id, nb.score AS score, {centred} AS centred
FROM entity_vectors ev1
JOIN search_sources ss1 ON ss1.id = ev1.search_source_id
JOIN centre c ON c.project_id = ev1.project_id
JOIN enabled ON enabled.project_id = ev1.project_id AND enabled.source_type = ev1.source_type
JOIN {target_groups} AS kind(project_id, other_type)
  ON kind.project_id = ev1.project_id OR kind.project_id = ANY(CAST(:peer_ids AS integer[]))
JOIN centre other_c ON other_c.project_id = kind.project_id
JOIN enabled other_enabled ON other_enabled.project_id = kind.project_id
                          AND other_enabled.source_type = kind.other_type
CROSS JOIN LATERAL ({lateral}) nb
JOIN search_sources ss2 ON ss2.id = nb.search_source_id
WHERE ev1.model_id = {model_id}
  AND ev1.source_type IN ('issue', 'wiki_page')
  AND {scope}
ORDER BY ev1.project_id, ev1.source_type, ss1.entity_id, nb.score DESC
"""

_EXACT_TARGET_GROUPS = "unnest(CAST(:kind_projects AS integer[]), CAST(:kind_types AS text[]))"
_INDEXED_TARGET_GROUP = "(VALUES (CAST(:kind_project AS integer), CAST(:kind_type AS text)))"

# Exact: every vector of the project and kind, read through ix_entity_vectors_project_type, sorted.
_EXACT_NEIGHBOURS_SQL = """
    SELECT ev2.search_source_id, ev2.source_type, 1 - (ev2.vector <=> ev1.vector) AS score, ev2.vector
    FROM entity_vectors ev2
    WHERE ev2.model_id = {model_id}
      AND ev2.project_id = kind.project_id
      AND ev2.source_type = kind.other_type
      AND ev2.search_source_id <> ev1.search_source_id
    ORDER BY ev2.vector <=> ev1.vector
    LIMIT :candidates
"""

# Through the model's HNSW index: the distance repeats the index expression. The project and
# type are rendered as SQL literals so even a generic plan can use this group's statistics.
# With columns from an unnest join the planner estimates an average group, and may choose a
# B-tree scan and distance sort for every source item even when this group is very large.
_INDEXED_NEIGHBOURS_SQL = """
    SELECT ev2.search_source_id, ev2.source_type, 1 - ({distance}) AS score, ev2.vector
    FROM entity_vectors ev2
    WHERE ev2.model_id = {model_id}
      AND ev2.project_id = :kind_project
      AND ev2.source_type = :kind_type
      AND ev2.search_source_id <> ev1.search_source_id
    ORDER BY {distance}
    LIMIT :candidates
"""

# How many vectors of each kind the projects of the scope hold: what chooses the exact or the indexed ranking.
_NEIGHBOUR_GROUPS_SQL = """
SELECT ev.project_id, ev.source_type, count(*) AS n
FROM entity_vectors ev
WHERE ev.model_id = {model_id}
  AND ev.source_type IN ('issue', 'wiki_page')
  AND (ev.project_id = ANY(CAST(:peer_ids AS integer[])) OR ev.project_id IN (
                        SELECT ev1.project_id FROM entity_vectors ev1
                        JOIN search_sources ss1 ON ss1.id = ev1.search_source_id
                        WHERE ev1.model_id = {model_id} AND {scope}))
GROUP BY ev.project_id, ev.source_type
"""

#: An iterative scan filtered to one project's kind visits about (partition rows / the kind's rows)
#: tuples per candidate it keeps; it may visit this many times that before it stops.
NEIGHBOUR_SCAN_MARGIN = 4


#: A (project, kind) group of vectors and how many it holds.
_Group = tuple[int, str, int]


async def entity_neighbours(
    session: AsyncSession,
    model_id: int,
    *,
    candidates: int,
    min_items: int,
    project_id: int | None = None,
    issue_ids: Sequence[int] = (),
    page_ids: Sequence[int] = (),
    index_above: int | None = None,
    ef_search: int | None = None,
    peer_ids: Sequence[int] = (),
) -> list[Any]:
    """The nearest issues and pages of each item of a project (or of the issues and pages given).

    Rows: ``item_type``, ``item_id``, ``project_id``, ``other_type``,
    ``other_id``, ``score`` (cosine) and ``centred`` (cosine around the
    project's mean vector), ordered by item and best score first, at most
    *candidates* per item and kind.

    The neighbours of one kind in one project are ranked exactly (every
    vector of the kind, for every item) while the project holds at most
    *index_above* vectors of that kind (always, when it is None), and through
    the model's HNSW index above that: an approximate search per item, with
    the project and kind as filters of an iterative index scan in strict
    order (the candidates kept are the nearest it found), visiting at
    least *ef_search* candidates. Without iterative scans (pgvector before
    0.8) every kind is ranked exactly.
    """
    scope, params = _neighbour_scope(project_id, issue_ids, page_ids)
    # At most eight peer projects add two target groups each. A group's exact scan
    # follows the same size cutoff as home; larger groups use HNSW when supported.
    peer_ids = tuple(dict.fromkeys(peer_ids))[:SIMILAR_LINKS_MAX_PEERS]
    params |= {"candidates": candidates, "min_items": min_items, "peer_ids": list(peer_ids)}
    groups = await session.execute(text(_NEIGHBOUR_GROUPS_SQL.format(model_id=int(model_id), scope=scope)), params)
    counts = groups.all()
    params["centre_projects"] = sorted({row.project_id for row in counts})
    exact, indexed = _split_groups(counts, index_above)
    if indexed and not await _prepare_neighbour_scan(session, model_id, candidates, indexed, ef_search):
        exact, indexed = exact + indexed, []
    rows: list[Any] = []
    rankings = [(exact, False)] if exact else []
    rankings.extend(([group], True) for group in indexed)
    for groups_, by_index in rankings:
        rows += await _ranked_neighbours(session, model_id, scope, params, groups_, indexed=by_index)
    if peer_ids or len(rankings) > 1:
        rows.sort(key=lambda r: (r.project_id, r.item_type, r.item_id, -r.score))
    return rows


def _neighbour_scope(
    project_id: int | None, issue_ids: Sequence[int], page_ids: Sequence[int]
) -> tuple[str, dict[str, Any]]:
    """The condition on ``ev1`` and ``ss1`` choosing the items to rank, and its parameters."""
    if project_id is not None:
        return "ev1.project_id = :project_id", {"project_id": project_id}
    scope = (
        "((ev1.source_type = 'issue' AND ss1.entity_id = ANY(:issue_ids))"
        " OR (ev1.source_type = 'wiki_page' AND ss1.entity_id = ANY(:page_ids)))"
    )
    return scope, {"issue_ids": list(issue_ids), "page_ids": list(page_ids)}


def _split_groups(rows: Sequence[Any], index_above: int | None) -> tuple[list[_Group], list[_Group]]:
    """The groups ranked exactly (at most *index_above* vectors, or all when it is None), and the others."""
    groups = [(int(project_id), str(kind), int(count)) for project_id, kind, count in rows]
    if index_above is None:
        return groups, []
    return [g for g in groups if g[2] <= index_above], [g for g in groups if g[2] > index_above]


async def _ranked_neighbours(
    session: AsyncSession,
    model_id: int,
    scope: str,
    params: dict[str, Any],
    groups: Sequence[_Group],
    *,
    indexed: bool,
) -> list[Any]:
    """The neighbours of the scope's items among the (project, kind) *groups*, exactly or through the index."""
    if indexed:
        dims = await session.scalar(select(EmbeddingModel.dimensions).where(EmbeddingModel.id == model_id))
        distance = f"{vector_cast('ev2.vector', int(dims or 0))} <=> {vector_cast('ev1.vector', int(dims or 0))}"
        lateral = _INDEXED_NEIGHBOURS_SQL.format(model_id=int(model_id), distance=distance)
        target_groups = _INDEXED_TARGET_GROUP
        ((project, kind, _count),) = groups
        targets: dict[str, Any] = {"kind_project": project, "kind_type": kind}
    else:
        lateral = _EXACT_NEIGHBOURS_SQL.format(model_id=int(model_id))
        target_groups = _EXACT_TARGET_GROUPS
        targets = {
            "kind_projects": [group[0] for group in groups],
            "kind_types": [group[1] for group in groups],
        }
    centred = "1 - ((nb.vector::vector - other_c.m) <=> (ev1.vector::vector - c.m))"
    sql = _NEIGHBOURS_SQL.format(
        model_id=int(model_id), scope=scope, centred=centred, lateral=lateral, target_groups=target_groups
    )
    statement = text(sql)
    if indexed:
        statement = statement.bindparams(
            bindparam("kind_project", type_=Integer, literal_execute=True),
            bindparam("kind_type", type_=String, literal_execute=True),
        )
    return list(await session.execute(statement, params | targets))


async def nearest_issues(
    session: AsyncSession,
    model_id: int,
    project_id: int,
    vector: str,
    *where: ColumnElement[bool],
    limit: int,
    index_above: int,
    ef_search: int | None = None,
) -> list[tuple[Issue, float]]:
    """The project's issues whose document vector is nearest to *vector* (a pgvector literal), best first.

    With their cosine similarity. *where*: conditions over ``issues`` they must meet (what a reader may
    see), part of the search itself: an issue left out neither shows nor takes a place. Ranked exactly
    up to *index_above* issues, through the model's index above that, as :func:`entity_neighbours`.
    """
    model = literal(int(model_id), Integer, literal_execute=True)
    here = (EntityVector.model_id == model, EntityVector.project_id == project_id, EntityVector.source_type == "issue")
    count = int(await session.scalar(select(func.count()).select_from(EntityVector).where(*here)) or 0)
    if not count:
        return []
    column, dims = "entity_vectors.vector", None
    if count > index_above and await _prepare_neighbour_scan(
        session, model_id, limit, [(project_id, "issue", count)], ef_search
    ):
        dims = int(await session.scalar(select(EmbeddingModel.dimensions).where(EmbeddingModel.id == model_id)) or 0)
        column = vector_cast(column, dims)
    distance = literal_column(f"({column})").op("<=>", return_type=Float())(
        cast(literal(vector, String), HALFVEC(dims))
    )
    rows = await session.execute(
        select(Issue, (1 - distance).label("score"))
        .join(SearchSource, and_(SearchSource.source_type == "issue", SearchSource.entity_id == Issue.id))
        .join(EntityVector, EntityVector.search_source_id == SearchSource.id)
        .where(*here, *where)
        .order_by(distance)
        .limit(limit)
    )
    return [(issue, float(score)) for issue, score in rows.tuples()]


async def _prepare_neighbour_scan(
    session: AsyncSession, model_id: int, candidates: int, groups: Sequence[_Group], ef_search: int | None
) -> bool:
    """Set this transaction up for the indexed neighbour searches of *groups*; False without iterative scans.

    The scan of the smallest group visits the most tuples: about the
    partition's rows over the group's, per candidate kept.
    """
    if not await prepare_index_scan(session):
        return False
    # Strict order: the scan returns the tuples it found in distance order, so LIMIT keeps the best ones
    # found. Relaxed order (what semantic search uses, re-ranking afterwards) could hand LIMIT tuples
    # that a later step of the scan would have beaten.
    await session.execute(text("SELECT set_config('hnsw.iterative_scan', 'strict_order', true)"))
    if ef_search is not None:
        wanted = max(int(ef_search), int(candidates))
        await session.execute(text("SELECT set_config('hnsw.ef_search', :ef, true)"), {"ef": str(min(wanted, 1000))})
    total = max(await _partition_rows(session, model_id), 1)
    smallest = max(min(count for _project, _kind, count in groups), 1)
    tuples = -(-candidates * NEIGHBOUR_SCAN_MARGIN * total // smallest)
    await set_max_scan_tuples(session, min(max(tuples, MAX_SCAN_TUPLES), max(total, MAX_SCAN_TUPLES)))
    return True


async def _partition_rows(session: AsyncSession, model_id: int) -> int:
    """Rows of the model's ``entity_vectors`` partition: the planner's estimate, or a count when never analyzed."""
    estimate = await session.scalar(
        text("SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(:partition)"),
        {"partition": ENTITIES.partition(model_id)},
    )
    if estimate is not None and estimate > 0:
        return int(estimate)
    return int(
        (
            await session.execute(
                select(func.count()).select_from(EntityVector).where(EntityVector.model_id == model_id)
            )
        ).scalar_one()
    )


async def largest_entity_kind(session: AsyncSession, model_id: int, project_id: int) -> int:
    """How many document vectors the project's largest kind (issues or pages) holds for *model_id*."""
    largest = await session.scalar(
        select(func.count())
        .select_from(EntityVector)
        .where(
            EntityVector.model_id == model_id,
            EntityVector.project_id == project_id,
            EntityVector.source_type.in_(("issue", "wiki_page")),
        )
        .group_by(EntityVector.source_type)
        .order_by(func.count().desc())
        .limit(1)
    )
    return int(largest or 0)


async def entity_items_after(
    session: AsyncSession, model_id: int, project_id: int, after: tuple[str, int] | None, limit: int
) -> list[tuple[str, int]]:
    """The next *limit* ``(type, id)`` items of the project with a vector of *model_id*, in order, after *after*."""
    query = (
        select(EntityVector.source_type, SearchSource.entity_id)
        .join(SearchSource, SearchSource.id == EntityVector.search_source_id)
        .where(
            EntityVector.model_id == model_id,
            EntityVector.project_id == project_id,
            EntityVector.source_type.in_(("issue", "wiki_page")),
        )
        .order_by(EntityVector.source_type, SearchSource.entity_id)
        .limit(limit)
    )
    if after is not None:
        key = tuple_(EntityVector.source_type, SearchSource.entity_id)
        query = query.where(key > tuple_(literal(after[0]), literal(int(after[1]))))
    return [(str(kind), int(entity_id)) for kind, entity_id in await session.execute(query)]


# The centred cosine of the root's document vector with each of some issues and pages, around the
# mean vector of the root's project (the context pack's similarity bonus). No row for an item without
# a vector, and none at all when the root has none or its project has fewer than :min_items vectors.
_CENTRED_TO_ROOT_SQL = """
WITH root AS (
    SELECT ev.vector::vector AS v, ev.project_id
    FROM entity_vectors ev
    JOIN search_sources ss ON ss.id = ev.search_source_id
    WHERE ev.model_id = {model_id} AND ev.source_type = :root_type AND ss.entity_id = :root_id
),
centre AS (
    SELECT avg(ev.vector::vector) AS m
    FROM entity_vectors ev
    JOIN root ON root.project_id = ev.project_id
    WHERE ev.model_id = {model_id} AND ev.source_type IN ('issue', 'wiki_page')
    HAVING count(*) >= :min_items
)
SELECT ev.source_type, ss.entity_id, {centred} AS centred
FROM entity_vectors ev
JOIN search_sources ss ON ss.id = ev.search_source_id
CROSS JOIN root
CROSS JOIN centre
WHERE ev.model_id = {model_id}
  AND ((ev.source_type = 'issue' AND ss.entity_id = ANY(:issue_ids))
       OR (ev.source_type = 'wiki_page' AND ss.entity_id = ANY(:page_ids)))
"""


async def centred_to_root(
    session: AsyncSession,
    model_id: int,
    root: tuple[str, int],
    *,
    issue_ids: Sequence[int],
    page_ids: Sequence[int],
    min_items: int,
) -> dict[tuple[str, int], float]:
    """``{(type, id): centred cosine to root}`` for the issues and pages given that have a vector.

    The centre is the mean of every vector of the root's project, whatever the
    reader may see, as for the link suggestions (``_NEIGHBOURS_SQL``). Accepted:
    the mean is an aggregate, so hidden items move the score of a visible one
    only slightly and never show up in it; the items scored are the caller's,
    already filtered for the reader.
    """
    if not issue_ids and not page_ids:
        return {}
    centred = CENTRED_COSINE_SQL.format(a="ev.vector::vector", b="root.v", m="centre.m")
    sql = _CENTRED_TO_ROOT_SQL.format(model_id=int(model_id), centred=centred)
    params = {
        "root_type": root[0],
        "root_id": int(root[1]),
        "issue_ids": list(issue_ids),
        "page_ids": list(page_ids),
        "min_items": min_items,
    }
    rows = await session.execute(text(sql), params)
    return {(source_type, entity_id): float(score) for source_type, entity_id, score in rows}


# Rankings of the suggestion evaluation, computed from the chunk embeddings with no stored state.

_CHUNK_MEAN_SQL = """
WITH vec AS (
    SELECT ss.source_type, ss.entity_id, l2_normalize(avg(ce.embedding::vector)) AS v
    FROM search_sources ss
    JOIN search_chunks sc ON sc.source_id = ss.id
    JOIN chunk_embeddings ce ON ce.chunk_id = sc.id AND ce.model_id = {model_id}
    WHERE ss.project_id = :project_id AND ss.source_type IN ('issue', 'wiki_page')
    GROUP BY ss.source_type, ss.entity_id
),
centre AS (SELECT avg(v) AS m, count(*) AS n FROM vec)
SELECT o.source_type, o.entity_id, 1 - (o.v <=> s.v) AS score, {centred} AS centred, centre.n AS n
FROM vec s
CROSS JOIN centre
JOIN vec o ON NOT (o.source_type = s.source_type AND o.entity_id = s.entity_id)
WHERE s.source_type = 'issue' AND s.entity_id = :issue_id AND o.source_type = ANY(:types)
ORDER BY o.v <=> s.v
LIMIT :n
"""

_BEST_CHUNK_SQL = """
WITH q AS (
    SELECT ce.embedding
    FROM search_sources s
    JOIN search_chunks c ON c.source_id = s.id
    JOIN chunk_embeddings ce ON ce.chunk_id = c.id AND ce.model_id = {model_id}
    WHERE s.source_type = 'issue' AND s.entity_id = :issue_id
)
SELECT ss.source_type, ss.entity_id, max(1 - (ce.embedding <=> q.embedding)) AS score
FROM q
CROSS JOIN search_sources ss
JOIN search_chunks sc ON sc.source_id = ss.id
JOIN chunk_embeddings ce ON ce.chunk_id = sc.id AND ce.model_id = {model_id}
WHERE ss.project_id = :project_id
  AND ss.source_type = ANY(:types)
  AND NOT (ss.source_type = 'issue' AND ss.entity_id = :issue_id)
GROUP BY ss.source_type, ss.entity_id
ORDER BY score DESC
LIMIT :n
"""


async def _ranking(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
    return list(await session.execute(text(sql), params))


async def chunk_mean_ranking(
    session: AsyncSession, model_id: int, *, project_id: int, issue_id: int, types: Sequence[str], n: int
) -> list[Any]:
    """An issue's neighbours by the mean of each item's chunk embeddings: ``source_type``, ``entity_id``,
    ``score``, ``centred`` (around the project's mean) and ``n`` (the project's item count)."""
    centred = CENTRED_COSINE_SQL.format(a="o.v", b="s.v", m="centre.m")
    sql = _CHUNK_MEAN_SQL.format(model_id=int(model_id), centred=centred)
    return await _ranking(session, sql, _ranking_params(project_id, issue_id, types, n))


async def best_chunk_ranking(
    session: AsyncSession, model_id: int, *, project_id: int, issue_id: int, types: Sequence[str], n: int
) -> list[Any]:
    """An issue's neighbours by the best pair of chunks: ``source_type``, ``entity_id``, ``score``."""
    sql = _BEST_CHUNK_SQL.format(model_id=int(model_id))
    return await _ranking(session, sql, _ranking_params(project_id, issue_id, types, n))


def _ranking_params(project_id: int, issue_id: int, types: Sequence[str], n: int) -> dict[str, Any]:
    return {"project_id": project_id, "issue_id": issue_id, "types": list(types), "n": n}
