"""The graph features at the two lowest AI levels, and the "no AI" fixture itself.

Level 0 (no default embedding model, no provider): the context pack and the link graph answer from rules
and stored links alone, say why there is no ``suggested`` section, and nothing calls an AI.
Level 1 (a mock default embedding model with vectors written by hand): the same read lists the similar
item under ``suggested`` and ranks with the similarity bonus, so embedding suggestions take over once a
model is the default. No model is called at either level.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.search import EmbeddingModel
from specivo.services import context_pack
from specivo.services import link_suggestion_service as svc
from specivo.services.embedding_service import EmbeddingService
from specivo.testing.no_ai import AiCallError, AiGuard, install_guard, remove_ai_configuration
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page, rebuild
from tests.integration.link_suggestion_helpers import _no_queued_tasks, default_model, embed, fill

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

assert _no_queued_tasks  # the autouse fixture, imported to be active here

NOW = datetime(2026, 12, 1, tzinfo=UTC)
A = [1.0, 0.0, 0.0, 0.0]
NEAR_A = [0.95, 0.31, 0.0, 0.0]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    built = await build_world(db_session, "AIL")
    await grant(db_session, built.admin, built.home, ["*"])
    return built


def _section(data: dict, name: str) -> list[dict]:
    return next(s for s in data["sections"] if s["name"] == name)["items"]


async def test_level_zero_answers_from_stored_links_and_says_why_nothing_is_suggested(
    db_session, world, no_ai_instance: AiGuard
):
    root = await issue(db_session, world, world.home, "Payment retries", "See [[Retry policy]].")
    await page(db_session, world, world.home, "Retry policy", "Backoff doubles.")
    await issue(db_session, world, world.home, "Payment retry dashboard", "Retries, faster.")
    await rebuild(db_session, root)

    data = (await context_pack.build(db_session, world.reader, root.display_key, now=NOW)).as_dict()
    assert data["ai_level"] == 0
    assert [i["ref"] for i in _section(data, "specs")] == [f"wiki:{world.home.key}/retry-policy"]
    assert all(s["name"] != "suggested" or s["items"] == [] for s in data["sections"])
    assert {"section": "suggested", "code": "ai_level_0"} in data["gaps"]
    no_ai_instance.assert_none()


@pytest.mark.vector_storage
async def test_level_one_lists_the_similar_issue_once_a_mock_model_is_the_default(db_session, world):
    root = await issue(db_session, world, world.home, "Payment retries", "Retry failed payments.")
    similar = await issue(db_session, world, world.home, "Payment retry dashboard", "Retry failed payments faster.")
    model = await default_model(db_session, "ail-mock")
    await fill(db_session, world, model, world.home)
    await embed(db_session, model, root, A)
    await embed(db_session, model, similar, NEAR_A)
    await svc.refresh_vectors(db_session, model.id, project_id=world.home.id)
    await svc.compute_for_project(db_session, world.home.id)
    await rebuild(db_session, root)

    data = (await context_pack.build(db_session, world.reader, root.display_key, now=NOW)).as_dict()
    assert data["ai_level"] == 1
    suggested = _section(data, "suggested")
    assert [i["ref"] for i in suggested] == [similar.display_key]
    assert suggested[0]["state"] == "unconfirmed (similarity)" and suggested[0]["suggested"] is True
    assert all(gap["code"] != "ai_level_0" for gap in data["gaps"])


async def test_the_no_ai_fixture_takes_the_default_model_away_and_the_guard_fires(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    for other in (
        await db_session.execute(select(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)))
    ).scalars():
        other.is_default = False
    await db_session.flush()
    model = EmbeddingModel(
        name="ail-removed", provider="mock", model_name="ail-mock-32", dimensions=32, is_default=True
    )
    db_session.add(model)
    await db_session.flush()
    assert (await EmbeddingService().get_default_model(db_session)).id == model.id  # type: ignore[union-attr]

    await remove_ai_configuration(db_session)
    assert await EmbeddingService().get_default_model(db_session) is None
    row = (await db_session.execute(select(EmbeddingModel).where(EmbeddingModel.id == model.id))).scalar_one()
    assert row.is_default is False  # disabled, not deleted: the rollback of the test restores the default

    guard = install_guard(monkeypatch)
    with pytest.raises(AiCallError):
        await EmbeddingService().generate_embedding("anything", model)
    with pytest.raises(AiCallError):
        from specivo.services.llm_client import OpenAICompatibleClient

        OpenAICompatibleClient("http://localhost:1", "model", None)
    assert guard.attempts == ["EmbeddingService.generate_embedding", "OpenAICompatibleClient"]
    with pytest.raises(AssertionError, match="AI calls at level 0"):
        guard.assert_none()
