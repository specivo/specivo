"""Semantic search through the HNSW vector index of the model's partition of ``chunk_embeddings``.

Every embedding model has its own partition and HNSW index, on the vector cast
to the model's size (``specivo.search.vectors``). Semantic search limits the
candidates to the reader's projects: a reader whose projects hold few chunks
gets an exact ranking of them, any other an index scan filtered by project
inside pgvector's iterative scan; an administrator searching everything reads
the index unfiltered (``specivo.services.search_semantic_scan``). Rounds widen
the scan while too few candidates are visible. These tests check that:

- the semantic query is planned as an index scan once the index exists, with
  and without the project filter;
- results through the index equal the exact ranking;
- another project's chunks never take a filtered round's places, and visible
  results behind hidden ones of the reader's own projects are found by a
  wider round;
- a reader with few chunks is ranked exactly, and past the candidate cap one
  exact round over the reader's projects finds what the index rounds missed;
- a selective filter (an issue status) is ranked exactly over the chunks it
  leaves, from the start or after the index rounds, with an exact total;
  the total is a lower bound when that exact round times out or the filter
  leaves more chunks than an exact round may score;
- an administrator's total is counted over the widest index window, never
  over every embedding: a lower bound when the window is full, exact (and
  reached by the pages) when it holds the whole index;
- an older pgvector without iterative scans gets the exact ranking;
- a model of another size (768) is indexed and searched through its own index;
- hybrid search still fuses keyword and semantic hits through the index.

Rows are inserted with plain SQL so that no indexing events fire, and query
embeddings are fixed vectors, so distances are known in advance.

The model each test registers gets its partition and index in the test's own
transaction, so the graph holds that test's rows only. The index is still
approximate, so the tests that compare it with the exact ranking run against a
freshly built index with sequential scans off (``private_index_scans``).
"""

from __future__ import annotations

import logging
import math
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.postgres_support import MIN_PGVECTOR_VERSION, parse_version
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.schemas.search import SearchFilters
from specivo.search import vectors as vectors_module
from specivo.services import search_semantic_scan as scan_module
from specivo.services import search_service as search_service_module
from specivo.services.embedding_service import EmbeddingService
from specivo.services.search_keyword import SearchTimeoutError
from specivo.services.search_service import SearchService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory
from tests.integration.vector_index_helpers import index_name, private_index_scans
from tests.integration.vector_storage import ensure_storage

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DIMS = 384


# ---------------------------------------------------------------------------
# Vectors
# ---------------------------------------------------------------------------


def _unit(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def _axis(i: int, dims: int = DIMS) -> list[float]:
    vec = [0.0] * dims
    vec[i] = 1.0
    return vec


def _near(base: list[float], spread: float, rng: random.Random) -> list[float]:
    """A unit vector around *base*; a larger *spread* puts it further away."""
    return _unit([b + rng.gauss(0.0, spread) for b in base])


def _literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@dataclass
class World:
    model: EmbeddingModel
    admin: User
    viewer: User
    visible: Project
    hidden: Project
    lookups: dict[str, int]
    query: dict[str, list[float]]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """Two private projects; ``viewer`` is a member of ``visible`` only."""
    status = StatusFactory.build(name="Vec New")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Vec Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="Vec Normal")
    admin = AdminUserFactory.build(login="vecidx_admin", status="active")
    viewer = UserFactory.build(login="vecidx_viewer", status="active")
    visible = ProjectFactory.build(key="VECVIS", identifier="vecidx-visible", is_public=False)
    hidden = ProjectFactory.build(key="VECHID", identifier="vecidx-hidden", is_public=False)
    db_session.add_all([tracker, priority, admin, viewer, visible, hidden])
    await db_session.flush()

    role = Role(name="Vec Viewer", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    member = Member(user_id=viewer.id, project_id=visible.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))

    await db_session.execute(update(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)).values(is_default=False))
    model = EmbeddingModel(name="vecidx-mock", provider="mock", model_name="mock-384", dimensions=DIMS, is_default=True)
    db_session.add(model)
    await db_session.commit()
    await ensure_storage(db_session, model)

    query = {"vector": _axis(0)}

    async def fixed_embedding(self, text_: str, model_: EmbeddingModel, intent: str = "passage") -> list[float]:
        return query["vector"]

    monkeypatch.setattr(EmbeddingService, "generate_embedding", fixed_embedding)
    yield World(
        model=model,
        admin=admin,
        viewer=viewer,
        visible=visible,
        hidden=hidden,
        lookups={"tracker": tracker.id, "status": status.id, "priority": priority.id, "author": admin.id},
        query=query,
    )


_seq: dict[int, int] = {}


async def _add_issues(
    db: AsyncSession,
    world: World,
    project: Project,
    vectors: list[list[float]],
    subject: str = "Vector issue",
    *,
    private: bool = False,
) -> list[int]:
    """Insert one issue per vector, each with one chunk embedded as that vector (private ones by the admin)."""
    start = _seq.get(project.id, 0)
    _seq[project.id] = start + len(vectors)
    ids: list[int] = []
    for n, vec in enumerate(vectors, start=start + 1):
        issue_id = (
            await db.execute(
                text(
                    "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, "
                    "priority_id, author_id, subject, is_private, lock_version) "
                    "VALUES (:p, :k, :n, :t, :s, :pr, :a, :subj, :private, 1) RETURNING id"
                ),
                {
                    "private": private,
                    "p": project.id,
                    "k": project.key,
                    "n": n,
                    "t": world.lookups["tracker"],
                    "s": world.lookups["status"],
                    "pr": world.lookups["priority"],
                    "a": world.lookups["author"],
                    "subj": f"{subject} {n}",
                },
            )
        ).scalar_one()
        source_id = (
            await db.execute(
                text(
                    "INSERT INTO search_sources (source_type, entity_id, project_id) "
                    "VALUES ('issue', :e, :p) RETURNING id"
                ),
                {"e": issue_id, "p": project.id},
            )
        ).scalar_one()
        chunk_id = (
            await db.execute(
                text("INSERT INTO search_chunks (source_id, chunk_index, content) VALUES (:s, 0, :c) RETURNING id"),
                {"s": source_id, "c": f"{subject} {n}"},
            )
        ).scalar_one()
        await db.execute(
            text("INSERT INTO chunk_embeddings (chunk_id, model_id, embedding) VALUES (:c, :m, CAST(:v AS halfvec))"),
            {"c": chunk_id, "m": world.model.id, "v": _literal(vec)},
        )
        ids.append(issue_id)
    await db.commit()
    return ids


async def _bulk_random_issues(db: AsyncSession, world: World, project: Project, count: int) -> None:
    """Insert *count* issues with one randomly embedded chunk each, entirely in SQL."""
    params = {"p": project.id, "k": project.key, "n": count, "m": world.model.id, **world.lookups}
    await db.execute(
        text(
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, "
            "author_id, subject, lock_version) "
            "SELECT :p, :k, 100000 + g, :tracker, :status, :priority, :author, 'Bulk issue ' || g, 1 "
            "FROM generate_series(1, :n) g"
        ),
        params,
    )
    await db.execute(
        text(
            "INSERT INTO search_sources (source_type, entity_id, project_id) "
            "SELECT 'issue', id, project_id FROM issues WHERE project_id = :p AND sequence_number > 100000"
        ),
        params,
    )
    await db.execute(
        text(
            "INSERT INTO search_chunks (source_id, chunk_index, content) "
            "SELECT ss.id, 0, 'Bulk chunk ' || ss.entity_id FROM search_sources ss WHERE ss.project_id = :p "
            "AND NOT EXISTS (SELECT 1 FROM search_chunks sc WHERE sc.source_id = ss.id)"
        ),
        params,
    )
    await db.execute(
        text(
            "INSERT INTO chunk_embeddings (chunk_id, model_id, embedding) "
            "SELECT sc.id, :m, "
            "(SELECT array_agg(random() - 0.5) FROM generate_series(1, 384) WHERE sc.id > 0)::real[]::halfvec "
            "FROM search_chunks sc JOIN search_sources ss ON ss.id = sc.source_id WHERE ss.project_id = :p "
            "AND NOT EXISTS (SELECT 1 FROM chunk_embeddings ce WHERE ce.chunk_id = sc.id)"
        ),
        params,
    )
    await db.commit()


async def _search(db: AsyncSession, user: User, limit: int = 10, **kwargs: Any) -> list[tuple[str, int, float]]:
    results, _, _ = await SearchService().semantic_search(
        db, "vector query", user, limit=limit, skip_count=True, resolve_identifiers=False, **kwargs
    )
    return [(r.result_type, r.id, round(r.score, 5)) for r in results]


async def _exact(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, user: User, limit: int = 10, **kwargs: Any
) -> list[tuple[str, int, float]]:
    """The same search ranked exactly, without the index."""

    async def no_index(session: AsyncSession) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(vectors_module, "prepare_index_scan", no_index)
        return await _search(db, user, limit=limit, **kwargs)


def _rounds(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Semantic search round:")]


def _index_rounds_for_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send every reader through the filtered index scan, however few chunks their projects hold."""
    monkeypatch.setattr(scan_module, "SEMANTIC_EXACT_MAX_CHUNKS", 0)


def _captures_search(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Record the semantic search statements *db* runs (as text, with their parameters)."""
    captured: list[tuple[str, dict[str, Any]]] = []
    original = db.execute

    async def spy(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        if "candidate_count" in str(statement):
            captured.append((str(statement), dict(params)))
        return await original(statement, params, *args, **kwargs)

    monkeypatch.setattr(db, "execute", spy)
    return captured


# ---------------------------------------------------------------------------
# The index is in place and used
# ---------------------------------------------------------------------------


async def test_index_exists_and_is_valid(db_session: AsyncSession, world: World) -> None:
    row = (
        await db_session.execute(
            text(
                "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid), i.indrelid::regclass::text FROM pg_index i "
                "WHERE i.indexrelid = to_regclass(:name)"
            ),
            {"name": index_name(world.model)},
        )
    ).one()
    assert row[0] is True
    assert "USING hnsw (((embedding)::halfvec(384)) halfvec_cosine_ops)" in row[1]
    assert "WHERE" not in row[1]
    assert row[2] == f"chunk_embeddings_m{world.model.id}"


@pytest.mark.serial
async def test_semantic_query_plans_an_hnsw_index_scan(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With realistic statistics the planner itself picks the index for the candidate round.

    The same for a reader whose project holds a tenth of the partition, whose
    scan is filtered by project: the condition (``project_id + 0``) is kept
    out of the planner's estimates, so it does not trade the index for the
    project index and a sort at that selectivity. The partition holds 100,000
    rows: an index scan is only taken for readers with more than
    SEMANTIC_EXACT_MAX_CHUNKS chunks, and below about 60,000 rows the planner
    prefers a sequential scan and a sort for the ``+ 0`` form (an exact ranking
    of a partition that small).

    Serial: the index is dropped for the bulk insert and rebuilt afterwards
    (building is far quicker than 100,000 single inserts into the graph), which
    locks ``chunk_embeddings`` until the test's transaction rolls back.
    """
    name = index_name(world.model)
    index_def = (
        await db_session.execute(text("SELECT pg_get_indexdef(to_regclass(:name))"), {"name": name})
    ).scalar_one()
    await db_session.execute(text(f"DROP INDEX {name}"))
    await _bulk_random_issues(db_session, world, world.hidden, 90_000)
    await _bulk_random_issues(db_session, world, world.visible, 10_000)
    await db_session.execute(text(index_def))
    await db_session.execute(text(f"ANALYZE chunk_embeddings_m{world.model.id}"))

    original = db_session.execute
    captured = _captures_search(db_session, monkeypatch)
    world.query["vector"] = _unit([random.Random(7).gauss(0.0, 1.0) for _ in range(DIMS)])
    results = await _search(db_session, world.admin, limit=10)
    assert len(results) == 10
    # A reader of one project (10% of the rows; ranked exactly below SEMANTIC_EXACT_MAX_CHUNKS, so lowered):
    # the index scan carries the project condition and is still planned on the index.
    _index_rounds_for_everyone(monkeypatch)
    assert len(await _search(db_session, world.viewer, limit=10)) == 10

    assert len(captured) == 2, "the semantic query did not run"
    for sql, params in captured:
        assert params["candidates"] is not None, "the first round must go through the index"
        plan = "\n".join((await original(text("EXPLAIN " + sql), params)).scalars().all())
        assert f"Index Scan using {name}" in plan, plan
    assert "vector_projects" not in captured[0][1]
    assert captured[1][1]["vector_projects"] == [world.visible.id]


async def test_a_768_dimension_model_is_searched_through_its_index(
    db_session: AsyncSession, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A model of another size gets its own index, and the candidate round scans it."""
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    wide = EmbeddingModel(name="vecidx-768", provider="mock", model_name="mock-768", dimensions=768, is_default=True)
    db_session.add(wide)
    await db_session.commit()
    await ensure_storage(db_session, wide)
    world.model = wide
    world.query["vector"] = _axis(0, 768)
    rng = random.Random(3)
    await _add_issues(
        db_session, world, world.visible, [_near(_axis(0, 768), 0.05, rng) for _ in range(30)], subject="Wide"
    )

    plans: list[str] = []
    original = db_session.execute

    async def spy(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        if "candidate_count" in str(statement) and params and params.get("candidates"):
            plans.extend((await original(text("EXPLAIN " + str(statement)), params)).scalars().all())
        return await original(statement, params, *args, **kwargs)

    with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
        async with private_index_scans(db_session, wide):
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(db_session, "execute", spy)
                results = await _search(db_session, world.admin, limit=10)
    assert len(results) == 10
    assert _rounds(caplog)[0].startswith("Semantic search round: 40 candidates")
    assert any(f"Index Scan using {index_name(wide)}" in line for line in plans), "\n".join(plans)


# ---------------------------------------------------------------------------
# Correctness against the exact ranking
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_index_results_equal_exact_ranking(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rng = random.Random(11)
    await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(150)])
    await _add_issues(db_session, world, world.hidden, [_near(_axis(0), 0.08, rng) for _ in range(150)])

    # The viewer's 150 chunks are ranked exactly; sent through the filtered index, the same results.
    for user, through_index in ((world.admin, True), (world.viewer, False), (world.viewer, True)):
        caplog.clear()
        with monkeypatch.context() as patch:
            if through_index:
                patch.setattr(scan_module, "SEMANTIC_EXACT_MAX_CHUNKS", 0)
            with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
                async with private_index_scans(db_session, world.model):
                    via_index = await _search(db_session, user, limit=25)
        first = "Semantic search round: 100 candidates" if through_index else "Semantic search round: all candidates"
        assert _rounds(caplog)[0].startswith(first)
        assert via_index == await _exact(db_session, monkeypatch, user, limit=25)
        assert len(via_index) == 25

    # The viewer only ever sees the project they belong to.
    viewer_ids = {issue_id for _, issue_id, _ in await _search(db_session, world.viewer, limit=50)}
    hidden_ids = set(
        (
            await db_session.execute(text("SELECT id FROM issues WHERE project_id = :p"), {"p": world.hidden.id})
        ).scalars()
    )
    assert viewer_ids and not viewer_ids & hidden_ids


@pytest.mark.serial
async def test_deeper_pages_and_project_scope_match_exact_ranking(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(5)
    await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(120)])
    await _add_issues(db_session, world, world.hidden, [_near(_axis(0), 0.08, rng) for _ in range(120)])

    async with private_index_scans(db_session, world.model):
        page_two = await _search(db_session, world.admin, limit=10, offset=10)
        scoped = await _search(db_session, world.admin, limit=10, project_id=world.hidden.id)
    assert page_two == await _exact(db_session, monkeypatch, world.admin, limit=10, offset=10)
    assert scoped == await _exact(db_session, monkeypatch, world.admin, limit=10, project_id=world.hidden.id)
    hidden_ids = set(
        (
            await db_session.execute(text("SELECT id FROM issues WHERE project_id = :p"), {"p": world.hidden.id})
        ).scalars()
    )
    assert {issue_id for _, issue_id, _ in scoped} <= hidden_ids


# ---------------------------------------------------------------------------
# Visible results behind many hidden ones
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_other_projects_chunks_never_take_a_filtered_rounds_places(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Another project's chunks, all closer than the reader's, are skipped inside the index scan: one round."""
    _index_rounds_for_everyone(monkeypatch)
    rng = random.Random(13)
    hidden_ids = await _add_issues(db_session, world, world.hidden, [_near(_axis(0), 0.01, rng) for _ in range(60)])
    visible_ids = await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(400)])

    with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
        async with private_index_scans(db_session, world.model):
            via_index = await _search(db_session, world.viewer, limit=10)

    assert _rounds(caplog) == ["Semantic search round: 40 candidates, 10 of 10 results"]
    ids = [issue_id for _, issue_id, _ in via_index]
    assert len(ids) == 10
    assert set(ids) <= set(visible_ids)
    assert not set(ids) & set(hidden_ids)
    assert via_index == await _exact(db_session, monkeypatch, world.viewer, limit=10)


@pytest.mark.serial
async def test_wider_index_round_finds_visible_results_behind_hidden_ones(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """In the reader's own project, private issues of others fill the first round; a wider one reaches the rest."""
    _index_rounds_for_everyone(monkeypatch)
    rng = random.Random(13)
    private_ids = await _add_issues(
        db_session, world, world.visible, [_near(_axis(0), 0.01, rng) for _ in range(60)], private=True
    )
    visible_ids = await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(400)])

    with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
        async with private_index_scans(db_session, world.model):
            via_index = await _search(db_session, world.viewer, limit=10)

    assert _rounds(caplog) == [
        "Semantic search round: 40 candidates, 0 of 10 results",
        "Semantic search round: 640 candidates, 10 of 10 results",
    ]
    ids = [issue_id for _, issue_id, _ in via_index]
    assert len(ids) == 10
    assert set(ids) <= set(visible_ids)
    assert not set(ids) & set(private_ids)
    assert via_index == await _exact(db_session, monkeypatch, world.viewer, limit=10)


@pytest.mark.serial
async def test_a_reader_with_few_chunks_is_ranked_exactly(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fewer visible chunks than wanted, behind many closer hidden ones: one exact round over the reader's project."""
    rng = random.Random(17)
    await _add_issues(db_session, world, world.hidden, [_near(_axis(0), 0.01, rng) for _ in range(200)])
    visible_ids = await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(6)])

    captured = _captures_search(db_session, monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
        async with private_index_scans(db_session, world.model):
            results = await _search(db_session, world.viewer, limit=10)

    assert _rounds(caplog) == ["Semantic search round: all candidates, 6 of 10 results"]
    assert sorted(issue_id for _, issue_id, _ in results) == sorted(visible_ids)
    # The exact ranking scores the reader's project only, never every embedding.
    assert [params["vector_projects"] for _, params in captured] == [[world.visible.id]]
    assert "ce.project_id = ANY(:vector_projects)" in captured[0][0]
    assert results == await _exact(db_session, monkeypatch, world.viewer, limit=10)


@pytest.mark.serial
async def test_past_the_candidate_cap_one_exact_round_finds_the_rest(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The widest index round finds too few: one exact round over the reader's projects, never past them."""
    _index_rounds_for_everyone(monkeypatch)
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    rng = random.Random(19)
    await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.01, rng) for _ in range(150)], private=True)
    await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(300)])
    await _add_issues(db_session, world, world.hidden, [_near(_axis(0), 0.01, rng) for _ in range(50)])

    captured = _captures_search(db_session, monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
        async with private_index_scans(db_session, world.model):
            results = await _search(db_session, world.viewer, limit=10)

    assert _rounds(caplog) == [
        "Semantic search round: 40 candidates, 0 of 10 results",
        "Semantic search round: 100 candidates, 0 of 10 results",
        "Semantic search round: all candidates, 10 of 10 results",
    ]
    assert captured[-1][1]["vector_projects"] == [world.visible.id]
    assert "LIMIT :candidates" not in captured[-1][0]
    assert results == await _exact(db_session, monkeypatch, world.viewer, limit=10)


async def _filtered_admin_world(db: AsyncSession, world: World) -> tuple[int, list[int], list[int]]:
    """Many close issues of one status, a few matching ones of another: three close, six far behind."""
    rng = random.Random(41)
    status = StatusFactory.build(name="Vec Waiting")
    db.add(status)
    await db.flush()
    await _add_issues(db, world, world.visible, [_near(_axis(0), 0.01, rng) for _ in range(150)])
    close = await _add_issues(db, world, world.hidden, [_near(_axis(0), 0.005, rng) for _ in range(3)])
    far = await _add_issues(db, world, world.hidden, [_near(_axis(0), 0.08, rng) for _ in range(6)])
    await db.execute(
        text("UPDATE issues SET status_id = :s WHERE id = ANY(:ids)"), {"s": status.id, "ids": close + far}
    )
    return status.id, close, far


async def _semantic_page(db: AsyncSession, user: User, **kwargs: Any) -> tuple[set[int], int, bool]:
    results, total, lower_bound = await SearchService().semantic_search(
        db, "vector query", user, limit=10, resolve_identifiers=False, **kwargs
    )
    return {r.id for r in results}, total, lower_bound


@pytest.mark.serial
async def test_a_selective_filter_is_ranked_exactly_over_its_own_chunks(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An administrator's status filter keeps 9 of 159 issues: one exact round over their chunks, no index round.

    The true nearest results and an exact total, however many chunks the
    instance holds: the prefilter, not the reader's scope, bounds the round.
    """
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    status_id, close, far = await _filtered_admin_world(db_session, world)

    captured = _captures_search(db_session, monkeypatch)
    async with private_index_scans(db_session, world.model):
        found = await _semantic_page(db_session, world.admin, filters=SearchFilters(status_id=status_id))

    assert found == (set(close + far), 9, False)
    assert len(captured) == 1
    assert "LIMIT :candidates" not in captured[0][0]
    assert "ce.chunk_id IN (" in captured[0][0]


@pytest.mark.serial
async def test_past_the_candidate_cap_the_exact_round_scores_only_the_filters_chunks(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More filtered chunks than an upfront exact scan takes: index rounds, then one exact round over them.

    The bound of that round is the number of chunks the filter leaves (9),
    not the administrator's scope (159), which here is over it.
    """
    _index_rounds_for_everyone(monkeypatch)
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    monkeypatch.setattr(scan_module, "SEMANTIC_EXACT_PASS_MAX_CHUNKS", 100)
    status_id, close, far = await _filtered_admin_world(db_session, world)

    captured = _captures_search(db_session, monkeypatch)
    async with private_index_scans(db_session, world.model):
        found = await _semantic_page(db_session, world.admin, filters=SearchFilters(status_id=status_id))

    assert found == (set(close + far), 9, False)
    assert [params.get("candidates") for _, params in captured] == [40, 100, None]
    assert "ce.chunk_id IN (" in captured[-1][0]


@pytest.mark.serial
async def test_when_the_exact_round_times_out_the_total_is_what_was_found_as_a_lower_bound(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _index_rounds_for_everyone(monkeypatch)
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    status_id, close, _far = await _filtered_admin_world(db_session, world)
    bounded = search_service_module.run_bounded

    async def times_out_unless_limited(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
        if "LIMIT :candidates" not in sql:
            raise SearchTimeoutError
        return await bounded(session, sql, params)

    monkeypatch.setattr(search_service_module, "run_bounded", times_out_unless_limited)
    async with private_index_scans(db_session, world.model):
        found = await _semantic_page(db_session, world.admin, filters=SearchFilters(status_id=status_id))

    assert found == (set(close), 3, True)


@pytest.mark.serial
async def test_past_the_exact_round_bound_the_widest_round_is_a_lower_bound(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filter leaves more chunks than an exact round may score: no exact round runs."""
    _index_rounds_for_everyone(monkeypatch)
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    monkeypatch.setattr(scan_module, "SEMANTIC_EXACT_PASS_MAX_CHUNKS", 5)
    status_id, close, _far = await _filtered_admin_world(db_session, world)

    captured = _captures_search(db_session, monkeypatch)
    async with private_index_scans(db_session, world.model):
        found = await _semantic_page(db_session, world.admin, filters=SearchFilters(status_id=status_id))

    assert found == (set(close), 3, True)
    assert [params["candidates"] for _, params in captured] == [40, 100]


@pytest.mark.serial
async def test_an_administrators_total_is_counted_over_the_widest_window_never_every_embedding(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full first page, more matches than the widest window holds: its count, as a lower bound."""
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    rng = random.Random(23)
    await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.05, rng) for _ in range(160)])

    captured = _captures_search(db_session, monkeypatch)
    async with private_index_scans(db_session, world.model):
        ids, total, lower_bound = await _semantic_page(db_session, world.admin)

    assert (len(ids), total, lower_bound) == (10, 100, True)
    # Only index rounds: the page's, then the count over the widest window.
    assert [params["candidates"] for _, params in captured] == [40, 100]
    assert all("LIMIT :candidates" in sql for sql, _ in captured)


@pytest.mark.serial
async def test_an_exact_index_total_is_reached_by_the_pages(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The widest window holds the whole index: the total is exact, and paging through finds every match."""
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    rng = random.Random(29)
    issues = await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.05, rng) for _ in range(60)])

    seen: set[int] = set()
    totals: set[tuple[int, bool]] = set()
    async with private_index_scans(db_session, world.model):
        for offset in range(0, 60, 10):
            ids, total, lower_bound = await _semantic_page(db_session, world.admin, offset=offset)
            seen |= ids
            totals.add((total, lower_bound))

    assert totals == {(60, False)}
    assert seen == set(issues)


# ---------------------------------------------------------------------------
# Settings and pgvector versions
# ---------------------------------------------------------------------------


async def test_index_round_sets_ef_search_and_iterative_scan(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setattr(get_settings(), "search_hnsw_ef_search", 64)
    await _add_issues(db_session, world, world.visible, [_axis(0)])
    await _search(db_session, world.admin)

    ef_search = (await db_session.execute(text("SHOW hnsw.ef_search"))).scalar_one()
    iterative = (await db_session.execute(text("SHOW hnsw.iterative_scan"))).scalar_one()
    assert (ef_search, iterative) == ("64", "relaxed_order")


async def test_old_pgvector_ranks_exactly(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without iterative scans the index cannot feed the rounds, so the ranking is exact."""
    monkeypatch.setattr(vectors_module, "_iterative_scan", False)
    rng = random.Random(23)
    await _add_issues(db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(30)])

    with caplog.at_level(logging.DEBUG, logger=scan_module.__name__):
        results = await _search(db_session, world.admin, limit=10)
    assert _rounds(caplog) == ["Semantic search round: all candidates, 10 of 10 results"]
    assert len(results) == 10


@pytest.mark.parametrize(
    ("version", "supported"),
    [("0.8.0", True), ("0.8.2", True), ("0.10.1", True), ("0.7.4", False), ("0.5.1", False)],
)
async def test_pgvector_version_gate(version: str, supported: bool) -> None:
    assert (parse_version(version) >= MIN_PGVECTOR_VERSION) is supported


# ---------------------------------------------------------------------------
# Hybrid search
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_hybrid_search_fuses_index_hits_with_keyword_hits(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(29)
    hidden_ids = await _add_issues(
        db_session, world, world.hidden, [_near(_axis(0), 0.01, rng) for _ in range(80)], subject="Hidden gearbox"
    )
    semantic_ids = await _add_issues(
        db_session, world, world.visible, [_near(_axis(0), 0.08, rng) for _ in range(40)], subject="Semantic neighbour"
    )
    keyword_ids = await _add_issues(
        db_session, world, world.visible, [_near(_axis(1), 0.08, rng) for _ in range(3)], subject="Gearbox"
    )

    async with private_index_scans(db_session, world.model):
        results, total, _ = await SearchService().hybrid_search(db_session, "gearbox", world.viewer, limit=25)

    ids = [r.id for r in results]
    assert total >= len(ids) == 25
    assert not set(ids) & set(hidden_ids)
    # Keyword hits (FTS on the subject) and semantic neighbours both reach the page.
    assert set(keyword_ids) & set(ids)
    assert set(semantic_ids) & set(ids)
    assert any(r.sem_rank is not None for r in results)
    assert any(r.fts_rank is not None for r in results)
