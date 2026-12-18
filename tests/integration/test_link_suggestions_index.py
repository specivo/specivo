"""Suggested links of a large project come from the HNSW index: the same suggestions, seen by the same readers.

Above ``SIMILAR_LINKS_INDEX_ABOVE`` vectors of a kind in a project, the
neighbours of that kind are found through the model's HNSW index instead of
an exact ranking (``specivo.search.vectors.entity_neighbours``). The
threshold is lowered to 0 here, so a handful of items take the indexed path;
the index is rebuilt over the test's rows and sequential scans are off, so the
planner reads it (the plan is checked).

- The stored suggestions are the same in both ways.
- Who sees them does not change: an administrator, a member who may not see a
  private issue, a signed-in person outside the private project, an agent
  acting for a person, a service account working for a person with and
  without access, and an autonomous agent.
- With no embedding model (AI level 0) nothing is computed, nothing is
  stored and no embedder is called.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.link_suggestion import EntitySuggestion
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.search import vectors
from specivo.services import acting_principal
from specivo.services import link_suggestion_service as svc
from specivo.services.embedding_service import EmbeddingService
from specivo.services.entity_link_kinds import KIND_SIMILAR
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page, wiki_ref
from tests.integration.link_suggestion_helpers import _no_queued_tasks, default_model, embed, fill, key
from tests.integration.vector_index_helpers import index_name, private_index_scans

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

assert _no_queued_tasks  # the autouse fixture, imported to be active here

A = [1.0, 0.0, 0.0, 0.0]
NEAR_A = [0.95, 0.31, 0.0, 0.0]
B = [0.0, 1.0, 0.0, 0.0]

links = EntityLinkService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    clear_role_cache(db_session)
    world = await build_world(db_session, "SGI")
    yield world
    clear_role_cache(db_session)


async def _user(db: AsyncSession, login: str, *, works_for: User | None = None, service: bool = False) -> User:
    if service:
        user = ServiceAccountFactory.build(
            login=login, status="active", works_for_id=works_for.id if works_for is not None else None
        )
    else:
        user = UserFactory.build(login=login, status="active")
    db.add(user)
    await db.commit()
    return user


async def _stored(db: AsyncSession) -> dict[frozenset, float]:
    rows = (await db.execute(select(EntitySuggestion))).scalars().all()
    return {frozenset({row.source, row.target}): round(row.score, 4) for row in rows}


async def _similar(db: AsyncSession, user: User, root, principal: acting_principal.ActingPrincipal | None) -> set[str]:
    async def read() -> set[str]:
        try:
            graph = await links.get_links(db, user, key(root), kinds=[KIND_SIMILAR])
        except NotFoundError:
            return set()
        return {node.ref for node in graph.nodes if node.ref != root.display_key}

    if principal is None:
        return await read()
    with acting_principal.bound(principal):
        return await read()


async def _indexed_statements(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list:
    """Record the indexed neighbour statements the session runs: ``(sql, params)``."""
    seen: list = []
    original = db.execute

    async def spy(statement, params=None, *args, **kwargs):
        sql = getattr(statement, "text", "")
        if "halfvec(" in sql and "ev2.vector" in sql:
            seen.append((sql, dict(params or {})))
        return await original(statement, params, *args, **kwargs)

    monkeypatch.setattr(db, "execute", spy)
    return seen


async def test_the_indexed_search_stores_the_same_suggestions_and_readers_see_the_same(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_session
    model = await default_model(db, "sgi-mock")
    await fill(db, world, model, world.home)
    root = await issue(db, world, world.home, "Root")
    twin = await issue(db, world, world.home, "Twin")
    private = await issue(db, world, world.home, "Private twin", private=True)
    near = await page(db, world, world.home, "Near page")
    other = await issue(db, world, world.home, "Elsewhere")
    for item, vector in ((root, A), (twin, A), (private, A), (near, NEAR_A), (other, B)):
        await embed(db, model, item, vector)

    # Readers: an outsider, an agent for the reader, service accounts for a person with and without
    # access, and an autonomous agent (each agent a member of the project in its own right).
    outsider = await _user(db, "sgi_outsider")
    agent = await _user(db, "sgi_agent", works_for=world.reader, service=True)
    for_outsider = await _user(db, "sgi_for_outsider", works_for=outsider, service=True)
    autonomous = await _user(db, "sgi_autonomous", service=True)
    for account in (agent, for_outsider, autonomous):
        await grant(db, account, world.home, ["view_issues", "view_wiki"])
    readers = {
        "admin": (world.admin, None),
        "member": (world.reader, None),
        "outsider": (outsider, None),
        "agent for the member": (
            agent,
            acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=world.reader.id),
        ),
        # A service account's key call resolves its person from works_for (``acting_principal.resolve``).
        "service account for the member": (
            agent,
            acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=agent.works_for_id),
        ),
        "service account for an outsider": (
            for_outsider,
            acting_principal.ActingPrincipal(actor_id=for_outsider.id, on_behalf_of_id=outsider.id),
        ),
        "autonomous agent": (
            autonomous,
            acting_principal.ActingPrincipal(actor_id=autonomous.id, autonomous=True),
        ),
    }

    # Exact (the project is far below the threshold).
    await svc.compute_for_project(db, world.home.id)
    await db.commit()
    exact = await _stored(db)
    seen_exact = {name: await _similar(db, user, root, p) for name, (user, p) in readers.items()}
    assert frozenset({key(root), key(twin)}) in exact and frozenset({key(root), key(private)}) in exact

    # Indexed: every kind of every project is above a threshold of 0.
    monkeypatch.setattr(svc, "SIMILAR_LINKS_INDEX_ABOVE", 0)
    statements = await _indexed_statements(db, monkeypatch)
    async with private_index_scans(db, model, vectors.ENTITIES):
        await svc.compute_for_project(db, world.home.id)
        assert statements, "the indexed neighbour search did not run"
        sql, params = statements[-1]
        plan = (await db.execute(text("EXPLAIN (FORMAT JSON) " + sql), params)).scalar_one()
    monkeypatch.undo()
    await db.commit()
    plan_text = json.dumps(plan)
    assert index_name(model, vectors.ENTITIES) in plan_text
    assert await _stored(db) == exact

    seen_indexed = {name: await _similar(db, user, root, p) for name, (user, p) in readers.items()}
    assert seen_indexed == seen_exact
    near_ref = wiki_ref(world.home, "near-page")
    assert seen_exact["admin"] == {twin.display_key, private.display_key, near_ref}
    assert seen_exact["member"] == {twin.display_key, near_ref}
    assert seen_exact["outsider"] == set()
    assert seen_exact["agent for the member"] == {twin.display_key, near_ref}
    assert seen_exact["service account for an outsider"] == set()
    assert private.display_key not in seen_exact["autonomous agent"]


async def test_without_an_embedding_model_nothing_is_computed_and_no_embedder_is_called(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_session
    await db.execute(update(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)).values(is_default=False))
    await db.commit()
    root = await issue(db, world, world.home, "Root")

    async def no_embedding(*_args, **_kwargs):
        raise AssertionError("no embedder may be called at AI level 0")

    monkeypatch.setattr(EmbeddingService, "generate_embedding", no_embedding)
    monkeypatch.setattr(svc, "SIMILAR_LINKS_INDEX_ABOVE", 0)
    assert await svc.compute_for_project(db, world.home.id) == 0
    assert await svc.compute_for_items(db, [key(root)]) == 0
    assert await _stored(db) == {}


async def test_a_large_project_is_ranked_in_committed_chunks_that_resume_where_they_stopped(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chunks of two items, stopped after the first and resumed: the same suggestions as one exact pass."""
    db = db_session
    model = await default_model(db, "sgc-mock")
    await fill(db, world, model, world.home)
    items = [await issue(db, world, world.home, f"Twin {n}") for n in range(3)]
    near = await page(db, world, world.home, "Near page")
    for item, vector in ((items[0], A), (items[1], A), (items[2], NEAR_A), (near, NEAR_A)):
        await embed(db, model, item, vector)
    await svc.compute_for_project(db, world.home.id)
    await db.commit()
    exact = await _stored(db)
    assert len(exact) >= 3

    monkeypatch.setattr(svc, "SIMILAR_LINKS_INDEX_ABOVE", 0)
    monkeypatch.setattr(svc, "SIMILAR_LINKS_INDEX_CHUNK", 2)
    timeouts: list[str] = []
    original = db.execute

    async def spy(statement, params=None, *args, **kwargs):
        if "statement_timeout" in getattr(statement, "text", ""):
            timeouts.append(str((params or {}).get("limit")))
        return await original(statement, params, *args, **kwargs)

    monkeypatch.setattr(db, "execute", spy)
    async with private_index_scans(db, model, vectors.ENTITIES):
        stored, after = await svc.compute_project_chunks(db, world.home.id, should_stop=lambda: True)
        assert after is not None and after[0] == "issue"
        partial = await _stored(db)
        assert set(partial) <= set(exact)  # one chunk committed, the rest left to the next call
        more, done = await svc.compute_project_chunks(db, world.home.id, after=after)
    assert done is None
    assert await _stored(db) == exact
    assert stored + more == len(exact)  # each pair stored once, by whichever chunk found it first
    assert timeouts and set(timeouts) == {f"{svc.SIMILAR_LINKS_INDEX_STATEMENT_SECONDS}s"}
