"""Context pack at AI level 1: a default embedding model adds the similarity bonus and the ``suggested`` section.

Vectors are written by hand (``link_suggestion_helpers``), the typed link is
made by accepting a suggestion, and no model is ever called.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.relation import IssueRelation
from specivo.services import context_pack
from specivo.services import link_suggestion_service as svc
from specivo.services.link_suggestion_decisions import decide
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page, rebuild
from tests.integration.link_suggestion_helpers import _no_queued_tasks, default_model, embed, fill, key

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

assert _no_queued_tasks  # the autouse fixture, imported to be active here

NOW = datetime(2026, 12, 1, tzinfo=UTC)
A = [1.0, 0.0, 0.0, 0.0]
NEAR_A = [0.95, 0.31, 0.0, 0.0]
ALSO_NEAR_A = [0.9, 0.0, 0.43, 0.0]
FAR = [0.0, 0.0, 0.0, 1.0]
SIDEWAYS = [0.0, 1.0, 0.0, 0.0]


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    async def _no_model_call(*_args, **_kwargs):
        raise AssertionError("the context pack never calls an embedding model")

    monkeypatch.setattr("specivo.services.embedding_service.EmbeddingService.generate_embedding", _no_model_call)
    built = await build_world(db_session, "CPS")
    await grant(db_session, built.admin, built.home, ["*"])
    return built


@pytest.fixture
async def model(db_session: AsyncSession, world: World):
    made = await default_model(db_session, "cps-mock")
    await fill(db_session, world, made, world.home)
    return made


def _section(data: dict, name: str) -> list[dict]:
    return next(s for s in data["sections"] if s["name"] == name)["items"]


async def test_level_one_lists_the_similar_issue_only_under_suggested(db_session, world, model):
    home = world.home
    root = await issue(db_session, world, home, "Payment retries", "Retry failed payments. See [[Ledger notes]].")
    spec = await page(db_session, world, home, "Retry policy", f"Backoff doubles, see {root.display_key}.")
    ledger = await page(db_session, world, home, "Ledger notes", "The ledger keeps every attempt.")
    blocker = await issue(db_session, world, home, "Gateway timeouts", "Times out.")
    similar = await issue(db_session, world, home, "Payment retry dashboard", "Retry failed payments faster.")
    for item, vector in ((root, A), (spec, NEAR_A), (similar, ALSO_NEAR_A), (ledger, FAR), (blocker, SIDEWAYS)):
        await embed(db_session, model, item, vector)
    await svc.refresh_vectors(db_session, model.id, project_id=home.id)
    await svc.compute_for_project(db_session, home.id)
    await decide(db_session, world.admin, "accept", key(spec), key(root), link_type="documents")
    db_session.add(
        IssueRelation(issue_from_id=blocker.id, issue_to_id=root.id, relation_type="blocks", origin="person")
    )
    db_session.add(
        Decision(
            project_id=home.id,
            number=1,
            title="Retry three times",
            statement="Three retries.",
            author_id=world.admin.id,
            source_issue_id=root.id,
            origin="person",
        )
    )
    await db_session.commit()
    await rebuild(db_session, root, spec, ledger)

    data = (await context_pack.build(db_session, world.reader, root.display_key, now=NOW)).as_dict()
    assert data["ai_level"] == 1
    suggested = _section(data, "suggested")
    assert [item["ref"] for item in suggested] == [similar.display_key]
    assert suggested[0]["suggested"] is True and suggested[0]["state"] == "unconfirmed (similarity)"
    assert suggested[0]["why"] == ["similar"] and suggested[0]["rank"] is None
    assert similar.display_key not in [item["ref"] for item in _section(data, "issues")]
    ranked = sorted(
        (item for s in data["sections"] for item in s["items"] if item["rank"] is not None), key=lambda i: i["rank"]
    )
    assert [item["ref"] for item in ranked] == [
        f"wiki:{home.key}/retry-policy",  # 1.0 plus its bonus
        f"decision:{home.key}/1",
        blocker.display_key,
        f"wiki:{home.key}/ledger-notes",
    ]
    assert ranked[0]["provenance"]["origin"] == "similarity"


async def test_the_bonus_reorders_two_otherwise_equal_items(db_session, world, model):
    home = world.home
    root = await issue(db_session, world, home, "Root", "See [[Alpha]] and [[Zulu]].")
    alpha = await page(db_session, world, home, "Alpha", "Far from the root.")
    zulu = await page(db_session, world, home, "Zulu", "Close to the root.")
    for item, vector in ((root, A), (alpha, FAR), (zulu, NEAR_A)):
        await embed(db_session, model, item, vector)
    await svc.refresh_vectors(db_session, model.id, project_id=home.id)
    await rebuild(db_session, root)

    data = (await context_pack.build(db_session, world.reader, root.display_key, now=NOW)).as_dict()
    specs = _section(data, "specs")
    assert [item["ref"] for item in specs] == [f"wiki:{home.key}/zulu", f"wiki:{home.key}/alpha"]
    assert specs[0]["score"] > specs[1]["score"]
