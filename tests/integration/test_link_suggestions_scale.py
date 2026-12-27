"""Suggested links of a project with 30,000 items: through the HNSW index, in bounded time, with the exact top results.

A project holds 30,000 issue vectors (above ``SIMILAR_LINKS_INDEX_ABOVE``) and
600 page vectors (below it), in clusters of twelve near vectors around random
centres: every item's nearest neighbours of its kind are its cluster. The
whole project's neighbours are computed the way the sweep does
(``vectors.entity_neighbours``): the issues through the index (the plan of the
statement is checked, with no planner setting changed), the pages exactly. For
a fixed sample of items the indexed top ``SIMILAR_LINKS_TOP_K`` are compared
with the exact ranking's, allowing ties at the cut. The same model also has
vectors in many small projects, so the average project size is much smaller
than the large project being ranked.

Vectors have 16 dimensions, to keep the test quick; the bound and the recall
hold the same way for real models (384 dimensions and more), whose timings
are measured outside the suite. The sweep itself ranks such a project in
committed chunks of ``SIMILAR_LINKS_INDEX_CHUNK`` items; here the whole
project is one statement, the heaviest case of the ranking.

Vectors are written with plain SQL to search sources of their own (no issue
rows), and the model's index is built once over them, as an upgrade or a
backfill builds it. ``serial``: the index build and the project-wide search
are heavy, and would slow the other workers' tests.
"""

from __future__ import annotations

import json
import logging
import math
import random
import time

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    SIMILAR_LINKS_CANDIDATE_MARGIN,
    SIMILAR_LINKS_INDEX_ABOVE,
    SIMILAR_LINKS_INDEX_EF_SEARCH,
    SIMILAR_LINKS_MIN_ITEMS,
    SIMILAR_LINKS_TOP_K,
)
from specivo.search import vectors
from tests.factories.project import ProjectFactory
from tests.integration.vector_index_helpers import index_name, rebuild_hnsw_index
from tests.integration.vector_storage import add_model

pytestmark = [
    pytest.mark.vector_storage,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
]

logger = logging.getLogger(__name__)

DIMS = 16
CLUSTER = 12
ISSUES = 30_000
PAGES = 600
SMALL_PROJECTS = 200
SMALL_PROJECT_ISSUES = 5
NOISE = 0.03
SAMPLE = 200
#: Entity ids far past any other test's.
FIRST_ENTITY = 1_900_000_000
CANDIDATES = SIMILAR_LINKS_TOP_K + SIMILAR_LINKS_CANDIDATE_MARGIN
#: The indexed run takes about 15 s on a laptop; the exact ranking of the same project took 150 s.
MAX_SECONDS = 100


def _unit(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def _clustered(rng: random.Random, count: int) -> list[str]:
    out: list[str] = []
    centre: list[float] = []
    for n in range(count):
        if n % CLUSTER == 0:
            centre = _unit([rng.gauss(0.0, 1.0) for _ in range(DIMS)])
        vec = _unit([c + rng.gauss(0.0, NOISE) for c in centre])
        out.append("[" + ",".join(f"{v:.5f}" for v in vec) + "]")
    return out


async def _seed(db: AsyncSession, model_id: int, project_id: int) -> None:
    rng = random.Random(20261218)
    for kind, count, offset in (("issue", ISSUES, 0), ("wiki_page", PAGES, ISSUES)):
        await db.execute(
            text(
                "WITH src AS (INSERT INTO search_sources (source_type, entity_id, project_id)"
                " SELECT :kind, :first + g, :project FROM generate_series(0, :count - 1) g"
                " RETURNING id, entity_id)"
                " INSERT INTO entity_vectors (search_source_id, model_id, project_id, source_type, vector)"
                " SELECT src.id, :model, :project, :kind, CAST(v.vec AS halfvec)"
                " FROM src JOIN unnest(CAST(:vecs AS text[])) WITH ORDINALITY AS v(vec, n)"
                " ON src.entity_id = :first + v.n - 1"
            ),
            {
                "kind": kind,
                "first": FIRST_ENTITY + offset,
                "project": project_id,
                "count": count,
                "model": model_id,
                "vecs": _clustered(rng, count),
            },
        )


async def _seed_small_projects(db: AsyncSession, model_id: int) -> None:
    """Give the model a skewed distribution of vectors across projects."""
    await db.execute(
        text("""
            WITH small_projects AS (
                INSERT INTO projects (name, identifier, key, path)
                SELECT 'Small project ' || g, 'scale-small-' || g, 'SGSMALL' || g, CAST('small' || g AS ltree)
                FROM generate_series(1, :projects) g
                RETURNING id
            ), sources AS (
                INSERT INTO search_sources (source_type, entity_id, project_id)
                SELECT 'issue', CAST(:first AS bigint) - row_number() OVER (), id
                FROM small_projects CROSS JOIN generate_series(1, :issues_per_project)
                RETURNING id, entity_id, source_type, project_id
            )
            INSERT INTO entity_vectors (search_source_id, model_id, project_id, source_type, vector)
            SELECT sources.id, :model, sources.project_id, sources.source_type, CAST(v.vec AS halfvec)
            FROM sources JOIN unnest(CAST(:vecs AS text[])) WITH ORDINALITY AS v(vec, n)
            ON sources.entity_id = :first - v.n
        """),
        {
            "first": FIRST_ENTITY,
            "model": model_id,
            "projects": SMALL_PROJECTS,
            "issues_per_project": SMALL_PROJECT_ISSUES,
            "vecs": _clustered(random.Random(20261219), SMALL_PROJECTS * SMALL_PROJECT_ISSUES),
        },
    )


def _top(rows, k: int) -> dict[tuple[str, int, str], list[tuple[int, float]]]:
    """Each (item, kind)'s best *k* neighbours, as ``(id, score)``, best first."""
    out: dict[tuple[str, int, str], list[tuple[int, float]]] = {}
    for r in rows:
        out.setdefault((r.item_type, r.item_id, r.other_type), []).append((r.other_id, float(r.score)))
    return {key: sorted(found, key=lambda x: (-x[1], x[0]))[:k] for key, found in out.items()}


def _same_allowing_ties(exact: list[tuple[int, float]], indexed: list[tuple[int, float]]) -> bool:
    """The same top list, except items tied with the last one kept (equal scores at the cut)."""
    if [i for i, _ in exact] == [i for i, _ in indexed]:
        return True
    if len(exact) != len(indexed):
        return False
    cut = exact[-1][1]
    differing = {i for i, _ in exact} ^ {i for i, _ in indexed}
    scores = dict(exact) | dict(indexed)
    return all(abs(scores[i] - cut) < 1e-6 for i in differing)


async def test_a_project_of_30000_items_is_ranked_through_the_index_with_the_exact_top_results(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_session
    await db.execute(text("SET LOCAL statement_timeout = '60s'"))
    project = ProjectFactory.build(
        key="SGSCALE", identifier="sg-scale", is_public=False, modules=("issue_tracking", "wiki")
    )
    db.add(project)
    await db.flush()
    model = await add_model(db, name="sg-scale", provider="mock", model_name=f"scale-{DIMS}", dimensions=DIMS)
    await _seed(db, model.id, project.id)
    await _seed_small_projects(db, model.id)
    await rebuild_hnsw_index(db, model, vectors.ENTITIES)
    # Earlier tests roll their rows back, so autovacuum may have recorded this table as many pages with
    # hardly a row. The planner then scans all of it for every item, and the ranking times out.
    await db.execute(text("ANALYZE search_sources"))
    assert ISSUES > SIMILAR_LINKS_INDEX_ABOVE >= PAGES

    seen: list = []
    original = db.execute

    async def spy(statement, params=None, *args, **kwargs):
        sql = getattr(statement, "text", "")
        if "halfvec(" in sql and "ev2.vector" in sql:
            seen.append((statement, dict(params or {})))
        return await original(statement, params, *args, **kwargs)

    monkeypatch.setattr(db, "execute", spy)

    started = time.monotonic()
    whole = await vectors.entity_neighbours(
        db,
        model.id,
        candidates=CANDIDATES,
        min_items=SIMILAR_LINKS_MIN_ITEMS,
        project_id=project.id,
        index_above=SIMILAR_LINKS_INDEX_ABOVE,
        ef_search=SIMILAR_LINKS_INDEX_EF_SEARCH,
    )
    took = time.monotonic() - started
    logger.warning("Neighbours of %d items through the index: %.1f s", ISSUES + PAGES, took)
    assert took < MAX_SECONDS
    assert len(seen) == 1, "the issues are ranked by one indexed statement"
    statement, params = seen[0]
    assert (params["kind_project"], params["kind_type"]) == (project.id, "issue")
    explain = text("EXPLAIN (FORMAT JSON) " + statement.text)
    explain = explain.bindparams(*statement.compile().literal_execute_params)
    plan = json.dumps((await original(explain, params)).scalar_one())
    assert index_name(model, vectors.ENTITIES) in plan, plan
    tops = _top(whole, CANDIDATES)
    assert len(tops) == 2 * (ISSUES + PAGES), "every item has neighbours of both kinds"
    assert all(len(found) == CANDIDATES for found in tops.values())

    # A fixed sample: the indexed top-k against the exact ranking's (pages are exact both times).
    sample = sorted(random.Random(7).sample(range(ISSUES), SAMPLE))
    ids = [FIRST_ENTITY + n for n in sample]
    kwargs = {"candidates": CANDIDATES, "min_items": SIMILAR_LINKS_MIN_ITEMS, "issue_ids": ids}
    started = time.monotonic()
    exact = _top(await vectors.entity_neighbours(db, model.id, **kwargs), CANDIDATES)
    exact_took = time.monotonic() - started
    logger.warning("Exact neighbours of %d sampled items: %.1f s", SAMPLE, exact_took)
    indexed = {key: found for key, found in tops.items() if key[0] == "issue" and key[1] in set(ids)}
    assert set(indexed) == set(exact)

    mismatched = [
        key
        for key in exact
        if not _same_allowing_ties(exact[key][:SIMILAR_LINKS_TOP_K], indexed[key][:SIMILAR_LINKS_TOP_K])
    ]
    assert mismatched == []
    hits = sum(len({i for i, _ in exact[k]} & {i for i, _ in indexed[k]}) for k in exact)
    recall = hits / sum(len(exact[k]) for k in exact)
    logger.warning("Recall of all %d candidates against the exact ranking: %.4f", CANDIDATES, recall)
    assert recall >= 0.9
