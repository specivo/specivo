"""Decisions in semantic search, with the mock embedding provider: a hit by meaning, its scope and visibility.

The query shares no word with the decision, so a hit is a semantic one. The
readers are non-admin members (``reader`` sees decisions, ``outsider`` has
no membership).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.decision import Decision
from specivo.models.search import EmbeddingModel
from specivo.services.embedding_service import EmbeddingService
from specivo.services.search_service import SearchService
from tests.integration.decision_world import World, build_world, record
from tests.integration.vector_storage import ensure_storage

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DIMS = 384
_LOGIN_WORDS = ("token", "tokens", "session", "sessions", "credentials")
QUERY = "credentials"


def _unit(index: int) -> list[float]:
    vector = [0.0] * DIMS
    vector[index] = 1.0
    return vector


async def _fake_embedding(self, text_: str, model_: EmbeddingModel, intent: str = "passage") -> list[float]:
    words = {word.strip(".,").lower() for word in text_.split()}
    return _unit(0) if words & set(_LOGIN_WORDS) else _unit(1)


@pytest.fixture
async def world(db_session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(EmbeddingService, "generate_embedding", _fake_embedding)
    monkeypatch.setattr(get_settings(), "search_semantic_min_similarity", 0.5)
    w = await build_world(db_session, "DSS")
    await db_session.execute(update(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)).values(is_default=False))
    model = EmbeddingModel(name="dss-mock", provider="mock", model_name="mock-384", dimensions=DIMS, is_default=True)
    db_session.add(model)
    await db_session.commit()
    await ensure_storage(db_session, model)
    await record(client, w, title="Expire access tokens hourly", statement="A stolen token stops working soon.")
    decision_id = await db_session.scalar(select(Decision.id).where(Decision.project_id == w.project.id))
    assert decision_id is not None
    assert await EmbeddingService().embed_pending(db_session, [("decision", decision_id)]) >= 1
    await db_session.commit()
    return w


async def test_semantic_hit_scope_and_visibility(db_session: AsyncSession, world: World) -> None:
    w = world
    service = SearchService()
    hits, total, _ = await service.semantic_search(db_session, QUERY, user=w.user("reader"), project_id=w.project.id)
    assert [(h.result_type, h.title, h.status) for h in hits] == [("decision", f"decision:{w.prefix}/1", "accepted")]
    assert total == 1
    only, only_total, _ = await service.semantic_search(
        db_session, QUERY, user=w.user("reader"), project_id=w.project.id, scope="decisions"
    )
    assert [(h.result_type, h.title) for h in only] == [("decision", f"decision:{w.prefix}/1")]
    assert only_total == 1
    issues, issues_total, _ = await service.semantic_search(
        db_session, QUERY, user=w.user("reader"), project_id=w.project.id, scope="issues"
    )
    assert (issues, issues_total) == ([], 0)
    hidden, hidden_total, _ = await service.semantic_search(
        db_session, QUERY, user=w.user("outsider"), project_id=w.project.id
    )
    assert (hidden, hidden_total) == ([], 0)
