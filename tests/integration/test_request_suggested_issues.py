"""The issues nearest to a request: by stored vectors, and only what the reader may see."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.search import PassageEmbedding
from specivo.models.issue import Issue
from specivo.models.search import EmbeddingModel, SearchSource
from specivo.models.vectors import EntityVector
from specivo.search import vectors
from specivo.services import request_suggested_issues
from specivo.testing.no_ai import install_guard, remove_ai_configuration
from tests.integration.conversation_search_world import chunks
from tests.integration.ingest_world import conversation_of, sent
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle
from tests.integration.request_page_world import get, inbox_url
from tests.integration.request_world import build_request_world, client_says, link_to, listed, with_staff
from tests.integration.suggestion_world import join_chat
from tests.integration.vector_index_helpers import index_name, private_index_scans
from tests.integration.vector_storage import add_model

pytestmark = [
    pytest.mark.vector_storage,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
]

DIMS = 384


def _towards(x: float, y: float) -> list[float]:
    return [x, y] + [0.0] * (DIMS - 2)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "RSI")


@pytest.fixture
async def model(db_session: AsyncSession, world: World) -> EmbeddingModel:
    await remove_ai_configuration(db_session)
    return await add_model(
        db_session, name="rsi-mock", provider="mock", model_name="mock-384", dimensions=DIMS, is_default=True
    )


@pytest.fixture
async def source(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    model: EmbeddingModel,
    monkeypatch: pytest.MonkeyPatch,
) -> dict:
    """A chat with one request, two readers, and a guard: the answer comes from stored vectors alone."""
    source = await with_staff(client, db_session, world)
    await join_chat(db_session, world, source, "participant", "agent")
    await sent(client, world, source, client_says("c1", 1, text="The gate does not open"))
    install_guard(monkeypatch)
    return source


async def _embed_request(db: AsyncSession, source: dict, model: EmbeddingModel) -> None:
    chat = await conversation_of(db, source)
    assert chat is not None
    db.add_all(
        PassageEmbedding(
            kind=c.kind, chunk_id=c.id, model_id=model.id, project_id=c.project_id, embedding=_towards(1, 0)
        )
        for c in await chunks(db, chat)
    )
    await db.commit()


async def _embed_issue(db: AsyncSession, issue: Issue, model: EmbeddingModel, x: float, y: float) -> Issue:
    source = await db.scalar(
        select(SearchSource).where(SearchSource.source_type == "issue", SearchSource.entity_id == issue.id)
    )
    assert source is not None  # what saving the issue made
    db.add(
        EntityVector(
            search_source_id=source.id,
            model_id=model.id,
            project_id=issue.project_id,
            source_type="issue",
            vector=_towards(x, y),
        )
    )
    await db.commit()
    return issue


async def _plan(db: AsyncSession, model_id: int, project_id: int) -> str:
    """How the database answers :func:`vectors.nearest_issues` when it takes the way through the index."""
    sent: list[tuple[str, Any]] = []

    def note(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        if "<=>" in statement:
            sent.append((statement, parameters))

    connection = await db.connection()
    event.listen(connection.sync_connection, "before_cursor_execute", note)
    try:
        await vectors.nearest_issues(
            db, model_id, project_id, str(_towards(1, 0)), Issue.project_id == project_id, limit=2, index_above=0
        )
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", note)
    [(statement, parameters)] = sent
    plan = await connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
    return "\n".join(plan.scalars())


async def _suggested(client: AsyncClient, world: World, who: str, request: dict) -> dict:
    url = f"/api/v1/projects/{world.project.key}/conversation-requests/{request['id']}/suggested-issues/"
    resp = await call(client, world, who, "GET", url)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_the_nearest_a_reader_may_see(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, model: EmbeddingModel
) -> None:
    [request] = await listed(client, world)
    assert await _suggested(client, world, "author", request) == {
        "available": True,
        "indexed": False,
        "imported": False,
        "items": [],
    }
    await _embed_request(db_session, source, model)
    far = await _embed_issue(db_session, await add_issue(db_session, world, "crane"), model, 0, 1)
    near = await _embed_issue(db_session, await add_issue(db_session, world, "gate"), model, 1, 0.5)
    private = await add_issue(db_session, world, "secret gate", private_by="author")
    await _embed_issue(db_session, private, model, 1, 0)

    mine = await _suggested(client, world, "author", request)
    assert [i["ref"] for i in mine["items"]] == [private.display_key, near.display_key, far.display_key]
    assert mine["items"][0]["score"] == pytest.approx(1, abs=0.001)
    assert (mine["available"], mine["indexed"]) == (True, True)
    theirs = await _suggested(client, world, "participant", request)
    assert [i["ref"] for i in theirs["items"]] == [near.display_key, far.display_key]
    assert "secret" not in str(theirs)

    # The issue it is linked to is no suggestion any more.
    assert (await link_to(client, db_session, world, source, 1, near.display_key)).status_code == 201
    assert [i["ref"] for i in (await _suggested(client, world, "participant", request))["items"]] == [far.display_key]


async def test_the_link_dialog_offers_them(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, model: EmbeddingModel
) -> None:
    [request] = await listed(client, world)
    dialog = inbox_url(world, f"{request['id']}/dialog/link/")
    assert "request-suggested" not in (await get(client, world, "author", dialog)).text  # nothing is indexed yet
    await _embed_request(db_session, source, model)
    near = await _embed_issue(db_session, await add_issue(db_session, world, "gate <b>4</b>"), model, 1, 0.5)
    private = await add_issue(db_session, world, "secret gate", private_by="participant")
    await _embed_issue(db_session, private, model, 1, 0)
    page = (await get(client, world, "author", dialog)).text
    assert page.count('data-testid="request-suggested-issue"') == 1 and f'value="{near.display_key}"' in page
    # Enter in the field for another issue presses the first submit button: that must stay "Link".
    assert page.count('type="submit"') == 1 and f'type="button" name="suggested" value="{near.display_key}"' in page
    assert "gate &lt;b&gt;4" in page and "secret" not in page and private.display_key not in page


async def test_the_place_of_a_hidden_issue_is_not_felt(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    model: EmbeddingModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More hidden issues than the limit are nearer; through the index too the reader's own come back."""
    monkeypatch.setattr(request_suggested_issues, "LIMIT", 2)
    await _embed_request(db_session, source, model)
    for n in range(4):
        hidden = await add_issue(db_session, world, f"hidden {n}", private_by="author")
        await _embed_issue(db_session, hidden, model, 1, 0.01 * n)
    open_ones = [
        await _embed_issue(db_session, await add_issue(db_session, world, f"open {n}"), model, 1, 1 + n)
        for n in range(3)
    ]
    [request] = await listed(client, world)
    wanted = [issue.display_key for issue in open_ones[:2]]
    exact = await _suggested(client, world, "participant", request)
    assert [i["ref"] for i in exact["items"]] == wanted
    monkeypatch.setattr(request_suggested_issues, "SIMILAR_LINKS_INDEX_ABOVE", 0)
    async with private_index_scans(db_session, model, vectors.ENTITIES):
        plan = await _plan(db_session, model.id, world.project.id)
    assert index_name(model, vectors.ENTITIES) in plan
    indexed = await _suggested(client, world, "participant", request)
    assert [i["ref"] for i in indexed["items"]] == wanted


async def test_who_may_not_open_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, model: EmbeddingModel
) -> None:
    await _embed_request(db_session, source, model)
    [request] = await listed(client, world)
    url = f"/api/v1/projects/{world.project.key}/conversation-requests/{request['id']}/suggested-issues/"
    # "agent" is in the chat, its person is not.
    for who in ("member", "manager", "agent", "other_member"):
        resp = await call(client, world, who, "GET", url)
        missing = await call(client, world, who, "GET", url.replace(str(request["id"]), "999999"))
        assert (resp.status_code, resp.json()) == (404, missing.json()), who
