"""Model-free suggestions from indexed content and the shared graph visibility path."""

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.link_suggestion import EntityKeywordProfile, EntitySuggestion
from specivo.models.project import EnabledModule
from specivo.models.relation import IssueRelation
from specivo.models.search import EmbeddingModel, SearchSource
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.keyword_similarity import _CANDIDATES, neighbours, score, weighted_jaccard
from specivo.services.link_suggestion_decisions import decide
from specivo.services.link_suggestion_service import compute_for_items, compute_for_project
from tests.integration.link_graph_helpers import World, build_world, comment, issue, page
from tests.integration.link_suggestion_helpers import _no_queued_tasks, key

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]
assert _no_queued_tasks

FILLER_TITLES = (
    "Garden gate",
    "Train schedule",
    "Mirror frame",
    "Snow boots",
    "Camera cord",
    "Movie tickets",
    "Warehouse forklift",
    "Childcare survey",
    "Maple syrup",
    "Furniture polish",
    "Chalk pencils",
    "Plaster tile",
)
TITLE = "Invoice export CSV"
BODY = "Download invoice records as comma separated values"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "KLS")


async def test_profile_scores():
    assert weighted_jaccard({"invoice": 2, "export": 1}, {"invoice": 1, "csv": 1}) == pytest.approx(0.25)
    assert score({"invoice": 1}, {"invoice": 1}, 0.4) == pytest.approx(0.82)
    assert weighted_jaccard({}, {}) == 0


@pytest.mark.parametrize("non_default_state", [None, "building", "retired"])
async def test_keyword_matches_indexed_sources_without_a_model(db_session, world, monkeypatch, non_default_state):
    from specivo.services.embedding_service import EmbeddingService

    await db_session.execute(delete(EmbeddingModel))
    if non_default_state:
        db_session.add(
            EmbeddingModel(
                name="unused",
                provider="mock",
                model_name="unused",
                dimensions=32,
                is_default=False,
                state=non_default_state,
            )
        )
    root = await issue(db_session, world, world.home, TITLE, BODY)
    twin = await issue(db_session, world, world.home, TITLE, BODY)
    await compute_for_project(db_session, world.home.id)
    assert list(await db_session.scalars(select(EntitySuggestion))) == []
    for title in FILLER_TITLES:
        await issue(db_session, world, world.home, title)
    distant = await issue(db_session, world, world.home, "Refrigerator maintenance")
    await comment(db_session, world, distant, f"{TITLE} {BODY}", private=True)

    async def unexpected(*args, **kwargs):
        pytest.fail("Keyword suggestions called the embedder")

    monkeypatch.setattr(EmbeddingService, "embed_pending", unexpected)
    for _ in range(2):
        assert await compute_for_project(db_session, world.home.id) == 1
        rows = list(await db_session.scalars(select(EntitySuggestion)))
        assert [(r.source, r.target, r.method, r.model_id, r.score) for r in rows] == [
            (key(root), key(twin), "keyword", None, 1.0)
        ]
    await decide(db_session, world.admin, "dismiss", key(root), key(twin))
    assert await compute_for_project(db_session, world.home.id) == 0
    assert (await db_session.scalars(select(EntitySuggestion.status))).all() == ["dismissed"]


async def test_keyword_acceptance_and_live_setting(db_session, world):
    world.home.settings = {"similar_links_method": "keyword"}
    root = await issue(db_session, world, world.home, TITLE, BODY)
    twin = await issue(db_session, world, world.home, TITLE, BODY)
    for title in FILLER_TITLES:
        await issue(db_session, world, world.home, title)
    api = EntityLinkService()
    await compute_for_project(db_session, world.home.id)
    edges = (await api.get_links(db_session, world.reader, key(root), kinds=["similar"])).as_dict()["edges"]
    assert [(e["target"], e["method"], e["label"]) for e in edges] == [(twin.display_key, "keyword", "1.000")]

    world.home.settings = {"similar_links_method": "off"}
    await db_session.flush()
    assert not (await api.get_links(db_session, world.reader, key(root), kinds=["similar"])).edges
    assert await compute_for_project(db_session, world.home.id) == 0
    world.home.settings = {"similar_links_method": "keyword"}
    await db_session.flush()
    assert await compute_for_items(db_session, [key(root)], keyword_only=True) == 1
    await decide(db_session, world.admin, "accept", key(root), key(twin))
    relation = (await db_session.scalars(select(IssueRelation))).one()
    assert relation.origin == "similarity"
    assert relation.origin_detail == "keyword"
    assert await compute_for_project(db_session, world.home.id) == 0


async def test_profiles_respect_language_and_enabled_modules(db_session, world):
    world.home.settings = {"similar_links_method": "keyword"}
    world.hidden.settings = {"similar_links_method": "keyword"}
    world.hidden.fts_language = "simple"
    english = await issue(db_session, world, world.home, "Exports")
    simple = await issue(db_session, world, world.hidden, "Exports")
    disabled = await page(db_session, world, world.home, "Exports")
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.home.id, EnabledModule.name == "wiki")
    )
    await compute_for_project(db_session, world.home.id)
    await compute_for_project(db_session, world.hidden.id)
    rows = (
        await db_session.execute(
            select(SearchSource.source_type, SearchSource.entity_id, EntityKeywordProfile.lexemes).join(
                EntityKeywordProfile, EntityKeywordProfile.search_source_id == SearchSource.id
            )
        )
    ).all()
    assert {(kind, ident): words for kind, ident, words in rows} == {
        key(english): ["export"],
        key(simple): ["exports"],
    }
    assert key(disabled) not in {(kind, ident) for kind, ident, _ in rows}


async def test_keyword_candidates_are_capped_and_overlap_uses_gin(db_session, world):
    # A prolific term still sends only a bounded shortlist to the scorer.
    await db_session.execute(
        text("""
            WITH sources AS (
                INSERT INTO search_sources (source_type, entity_id, project_id)
                SELECT 'issue', n, :project_id
                FROM generate_series(1, :size) AS n
                RETURNING id
            )
            INSERT INTO entity_keyword_profiles (search_source_id, lexemes, weights, frequencies)
            SELECT id, ARRAY['invoice'], ARRAY[1::real], ARRAY[1] FROM sources
        """),
        {"project_id": world.home.id, "size": _CANDIDATES + 10},
    )
    source_id = await db_session.scalar(select(SearchSource.id).where(SearchSource.entity_id == 1))
    found = await neighbours(db_session, world.home.id, [source_id])
    assert len(found) == _CANDIDATES
    assert {row.item_id for row in found} == {1}

    # On a small fixture a sequential scan is cheaper. Also check the array
    # predicate can use the index when a scan of all profiles is expensive.
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = await db_session.scalars(
        text("EXPLAIN SELECT search_source_id FROM entity_keyword_profiles WHERE lexemes && ARRAY['invoice']")
    )
    assert any("ix_entity_keyword_profiles_lexemes" in line for line in plan)


async def test_keyword_project_settings_validation(admin_client, world):
    url = f"/api/v1/projects/{world.home.key}/"
    settings = (await admin_client.get(url)).json()
    assert settings["similar_links_method"] == "auto"
    assert settings["similar_links_keyword_threshold"] == 0.25
    for changes in (
        {"similar_links_method": "unknown"},
        {"similar_links_keyword_threshold": 0.049},
        {"similar_links_keyword_threshold": 0.901},
    ):
        assert (await admin_client.patch(url, json=changes)).status_code == 422

    response = await admin_client.patch(
        url, json={"similar_links_method": "keyword", "similar_links_keyword_threshold": 0.35}
    )
    assert response.status_code == 200
    assert response.json()["similar_links_method"] == "keyword"
    assert response.json()["similar_links_keyword_threshold"] == 0.35


async def test_high_id_match_beats_older_partial_matches(db_session, world):
    await db_session.execute(
        text("""
            WITH sources AS (
                INSERT INTO search_sources (source_type, entity_id, project_id)
                SELECT 'issue', n, :project_id
                FROM generate_series(1, :size) AS n
                ORDER BY n
                RETURNING id, entity_id
            )
            INSERT INTO entity_keyword_profiles (search_source_id, lexemes, weights, frequencies)
            SELECT id, CASE WHEN entity_id IN (1, :size) THEN ARRAY['invoice', 'export'] ELSE ARRAY['invoice'] END,
                CASE WHEN entity_id IN (1, :size) THEN ARRAY[1::real, 1::real] ELSE ARRAY[1::real] END,
                CASE WHEN entity_id IN (1, :size) THEN ARRAY[1, 1] ELSE ARRAY[1] END
            FROM sources
        """),
        {"project_id": world.home.id, "size": _CANDIDATES + 10},
    )
    source_id = await db_session.scalar(select(SearchSource.id).where(SearchSource.entity_id == 1))
    found = await neighbours(db_session, world.home.id, [source_id])
    assert found[0].other_id == _CANDIDATES + 10
    assert len(found) == _CANDIDATES


async def test_private_issues_are_excluded_from_project_document_frequencies(db_session, world):
    from specivo.models.link_suggestion import ProjectLexemeStat

    world.home.settings = {"similar_links_method": "keyword"}
    await issue(db_session, world, world.home, "Invoice public")
    await issue(db_session, world, world.home, "Invoice confidential", private=True)
    await compute_for_project(db_session, world.home.id)
    stats = dict((await db_session.execute(select(ProjectLexemeStat.lexeme, ProjectLexemeStat.ndoc))).all())
    assert stats["invoic"] == 1
    assert "confidenti" not in stats


async def test_keyword_sweep_resumes_after_a_committed_chunk(db_session, world, monkeypatch):
    from specivo.services import link_suggestion_service as suggestions

    monkeypatch.setattr(suggestions, "SIMILAR_LINKS_INDEX_CHUNK", 2)
    world.home.settings = {"similar_links_method": "keyword"}
    for title in FILLER_TITLES:
        await issue(db_session, world, world.home, title)
    first = await issue(db_session, world, world.home, TITLE, BODY)
    second = await issue(db_session, world, world.home, TITLE, BODY)
    stored, after = await suggestions.compute_project_chunks(db_session, world.home.id, should_stop=lambda: True)
    assert stored == 0
    assert after is not None
    assert await suggestions.compute_project_chunks(db_session, world.home.id, after=after) == (1, None)
    row = (await db_session.scalars(select(EntitySuggestion))).one()
    assert (row.source, row.target) == (key(first), key(second))


@pytest.mark.parametrize("mode", ["off", "embedding", "keyword", "auto"])
async def test_keyword_dispatch_respects_project_mode(db_session, world, monkeypatch, mode):
    queued = []
    monkeypatch.setattr("specivo.services.link_suggestion_service.dispatch_compute", lambda **kw: queued.append(kw))
    world.home.settings = {"similar_links_method": mode}
    root = await issue(db_session, world, world.home, TITLE, BODY)
    assert queued == ([{"items": {key(root)}, "keyword_only": True}] if mode in {"auto", "keyword"} else [])
