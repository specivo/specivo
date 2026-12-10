"""Semantic and hybrid search with an embedding model: nothing of a restricted meeting, for any reader.

The leak sweep runs without an embedding model, so its semantic and hybrid entries fall back to keyword search.
Here a mock model (deterministic vectors, no similarity cut-off: every visible chunk is a nearest neighbour) is
the default, the world's issues are embedded, and the recording of the restricted meeting is given chunks and
embeddings as if it had been indexed:

- the indexer never indexes a meeting's attachment (its source is removed, not written);
- semantic and hybrid search return no meeting attachment, and count none, for any reader, administrators
  included (the generic attachment routes refuse every meeting attachment, so search must not point at one);
- the participant's semantic search does run on vectors and finds the open issue (the positive control).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.search import SearchSource
from specivo.schemas.search import SearchSourceType
from specivo.services.embedding_service import EmbeddingService
from specivo.services.search_index_service import write_source_chunks
from tests.integration.leak_world import CANARIES, OPEN_MARKER, READERS, CanaryWorld
from tests.integration.vector_storage import add_model

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ATTACHMENT = SearchSourceType.ATTACHMENT.value
#: Every reader that holds an API key, and the administrator.
KEYED = tuple(r for r in READERS if r.who is not None and r.api)


async def _embedded(db: AsyncSession, cw: CanaryWorld) -> None:
    """The mock model as the default; the project's issues embedded; the recording given embedded chunks."""
    await add_model(db, name="leak-mock", provider="mock", model_name="mock-384", dimensions=384, is_default=True)
    service = EmbeddingService()
    for issue_id in (await db.scalars(select(Issue.id).where(Issue.project_id == cw.world.project.id))).all():
        await service.index_source(db, SearchSourceType.ISSUE, issue_id)
    text = f"{CANARIES['media']} recording of the board review"
    await db.run_sync(
        lambda s: write_source_chunks(s.connection(), ATTACHMENT, cw.attachment_id, cw.world.project.id, [text])
    )
    assert await service.embed_pending(db, [(ATTACHMENT, cw.attachment_id)]) == 1
    await db.commit()


async def test_the_indexer_never_indexes_a_meeting_recording(db_session: AsyncSession, canary: CanaryWorld) -> None:
    await EmbeddingService().index_source(db_session, SearchSourceType.ATTACHMENT, canary.attachment_id)
    found = await db_session.scalar(
        select(SearchSource.id).where(
            SearchSource.source_type == ATTACHMENT, SearchSource.entity_id == canary.attachment_id
        )
    )
    assert found is None


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_semantic_and_hybrid_search_return_no_meeting_recording(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld, mode: str
) -> None:
    await _embedded(db_session, canary)
    problems: list[str] = []
    for reader in KEYED:
        for scope in ("all", "attachments"):
            resp = await client.get(
                "/api/v1/search/",
                params={"q": "board review recording", "mode": mode, "scope": scope, "project_key": canary.key},
                headers={"Authorization": f"Bearer {canary.world.keys[reader.who or '']}"},
            )
            where = f"[{mode}/{scope}] {reader.name}"
            if resp.status_code != 200:
                if resp.status_code >= 500 or "CANARY" in resp.text:
                    problems.append(f"{where}: {resp.status_code} {resp.text[:200]}")
                continue
            body = resp.json()
            if "CANARY" in resp.text:
                problems.append(f"{where}: a canary in the answer")
            hits = [i for i in body["items"] if i["result_type"] == "attachment"]
            if hits:
                problems.append(f"{where}: attachment hits {hits}")
            if scope == "attachments" and body["total_count"] != 0:
                problems.append(f"{where}: counts {body['total_count']} attachments")
            if (body.get("type_counts") or {}).get("attachments", 0) != 0:
                problems.append(f"{where}: type_counts {body['type_counts']}")
    assert not problems, "\n".join(problems)


async def test_the_participant_semantic_search_runs_on_vectors_and_finds_the_open_issue(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    """The positive control: no word of the query is in the open issue, so only the vectors can find it."""
    await _embedded(db_session, canary)

    async def search(mode: str) -> dict:
        resp = await client.get(
            "/api/v1/search/",
            params={"q": "board review recording", "mode": mode, "project_key": canary.key},
            headers={"Authorization": f"Bearer {canary.world.keys['participant']}"},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert (await search("keyword"))["items"] == []
    found = await search("semantic")
    assert any(OPEN_MARKER in str(item) for item in found["items"]), found
