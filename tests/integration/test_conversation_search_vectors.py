"""Searching conversations by meaning: embedding the chunks, one index per model, and what a reader gets."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations import search as passage_search
from specivo.conversations.models.search import PassageChunk, PassageEmbedding
from specivo.core.config import get_settings
from specivo.models.search import EmbeddingModel
from specivo.services import acting_principal, conversation_embeddings
from specivo.services.embedding_service import EmbeddingService
from specivo.testing.no_ai import remove_ai_configuration
from tests.integration.conversation_search_world import NOW, chunks, found, open_chat, refs, said, write
from tests.integration.ingest_world import build_ingest_world, conversation_of
from tests.integration.meeting_world import World, forget_audit_throttle
from tests.integration.vector_storage import add_model

pytestmark = [
    pytest.mark.vector_storage,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
]

WORD = "harbour"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CSV")


@pytest.fixture
async def model(db_session: AsyncSession, world: World) -> EmbeddingModel:
    await remove_ai_configuration(db_session)
    return await add_model(
        db_session, name="csv-mock", provider="mock", model_name="mock-384", dimensions=384, is_default=True
    )


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession, model: EmbeddingModel) -> dict:
    return await open_chat(client, db_session, world)


async def _chunks(db: AsyncSession, source: dict) -> list[PassageChunk]:
    row = await conversation_of(db, source)
    assert row is not None
    return await chunks(db, row)


async def _vectors(db: AsyncSession, model: EmbeddingModel) -> set:
    return set(await db.scalars(select(PassageEmbedding.chunk_id).where(PassageEmbedding.model_id == model.id)))


async def test_new_chunks_are_embedded_and_found_by_meaning(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, model: EmbeddingModel
) -> None:
    await write(client, world, source, said("1", f"{WORD} one"), said("2", "crane two", minute=30))
    first, second = await _chunks(db_session, source)
    assert await conversation_embeddings.embed_chunks(db_session, "chat", [first.id]) == 1
    assert await _vectors(db_session, model) == {first.id}
    assert await conversations.count_chunks_to_embed(db_session, model.id) == 1
    assert await conversation_embeddings.embed_missing(db_session) == 1
    assert await _vectors(db_session, model) == {first.id, second.id}
    assert await conversation_embeddings.embed_missing(db_session) == 0

    for mode in ("semantic", "hybrid"):
        body = await found(client, world, "author", f"{WORD} one", mode=mode, scope="chats")
        if mode == "hybrid":
            assert body["items"][0]["sem_rank"] == 1
        assert body["items"][0]["snippet"].startswith("<mark>") or WORD in body["items"][0]["snippet"]
        assert body["total_count"] == len(body["items"])
        hidden = await found(client, world, "member", f"{WORD} one", mode=mode)
        assert (hidden["items"], hidden["total_count"]) == ([], 0)


async def test_the_index_of_a_model_reaches_every_partition_and_goes_with_it(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, model: EmbeddingModel
) -> None:
    await write(client, world, source, said("1", f"{WORD} one"))
    await conversation_embeddings.embed_missing(db_session)
    lacking = text(
        "SELECT count(*) FROM pg_partition_tree('conv.passage_embeddings') t WHERE t.isleaf AND NOT EXISTS ("
        " SELECT 1 FROM pg_index i WHERE i.indrelid = t.relid AND i.indisvalid"
        " AND pg_get_expr(i.indpred, i.indrelid) = :condition)"
    )
    condition = {"condition": f"(model_id = {model.id})"}
    assert await db_session.scalar(lacking, condition) == 0
    assert await conversations.ensure_vector_index(db_session, model.id, model.dimensions) is False

    assert await conversations.forget_embedding_model(db_session, model.id)
    assert await db_session.scalar(lacking, condition) > 0
    assert await _vectors(db_session, model) == set()


@pytest.mark.parametrize(("setting", "embedded"), [("recent", {2}), ("all", {1, 2}), ("off", set())])
async def test_the_setting_says_which_chunks_get_a_vector(
    client: AsyncClient,
    world: World,
    source: dict,
    db_session: AsyncSession,
    model: EmbeddingModel,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    embedded: set[int],
) -> None:
    monkeypatch.setattr(get_settings(), "conversation_embeddings", setting)
    await write(client, world, source, said("1", "Old", at=NOW - timedelta(days=548)), said("2", "New"))
    await conversation_embeddings.embed_missing(db_session)
    rows = await _chunks(db_session, source)
    kept = await _vectors(db_session, model)
    assert {row.first_number for row in rows if row.id in kept} == embedded
    assert await conversations.count_chunks_to_embed(db_session, model.id) == 0


async def test_a_vector_of_a_chunk_that_went_meanwhile_is_not_stored(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, model: EmbeddingModel
) -> None:
    await write(client, world, source, said("1", "The code is 4417"))
    (old,) = await _chunks(db_session, source)
    key = ("chat", old.id)
    await write(client, world, source, said("1", "The code is gone", version=1))
    assert await conversations.store_embeddings(db_session, model.id, [(key, [0.1] * 384)]) == 0
    assert await _vectors(db_session, model) == set()


async def test_the_index_scan_shows_a_reader_only_what_they_may_open(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, model: EmbeddingModel
) -> None:
    """The approximate path, forced: every hit is one the exact ranking has, and none a stranger gets."""
    await write(client, world, source, *(said(str(n), f"{WORD} {n}", minute=10 * n) for n in range(6)))
    await conversation_embeddings.embed_missing(db_session)
    vector = await EmbeddingService().generate_embedding(f"{WORD} 3", model)
    assert vector is not None
    meaning = passage_search.Meaning(model.id, 384, "[" + ",".join(map(str, vector)) + "]", None)

    async def ranked(who: str, exact: int, at_least: float | None = None) -> passage_search.Ranked:
        user = world.user(who)
        with acting_principal.signed_in(user.id):
            scope = await passage_search.resolve(db_session, user, passage_search.Filters())
        assert scope is not None
        limits = passage_search.Limits(candidates=100, exact=exact, rounds=(100,))
        return await passage_search.by_meaning(db_session, scope, replace(meaning, at_least=at_least), limits, 10)

    exact = await ranked("author", 1000)
    every = {hit.chunk_id for hit in exact.hits}
    assert (len(every), exact.counts, exact.is_lower_bound) == (6, {"chat": 6}, False)
    scanned = await ranked("author", 0)
    assert scanned.hits and {hit.chunk_id for hit in scanned.hits} <= every
    assert scanned.hits[0].score == pytest.approx(1.0, abs=0.01)
    assert scanned.counts == {"chat": len(scanned.hits)} and scanned.is_lower_bound
    # A hit clearly below the threshold was read too, so nothing nearer is missing.
    close = await ranked("author", 0, at_least=0.99)
    assert (close.counts, close.is_lower_bound) == ({"chat": 1}, False)


async def test_a_model_that_is_being_dropped_gets_no_vector(
    client: AsyncClient,
    world: World,
    source: dict,
    db_session: AsyncSession,
    model: EmbeddingModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await write(client, world, source, said("1", WORD))

    async def dropping(_session: AsyncSession, _model_id: int) -> bool:
        return True

    monkeypatch.setattr(conversation_embeddings.embedding_model_drop, "is_dropping", dropping)
    assert await conversation_embeddings.embed_missing(db_session) == 0
    assert await _vectors(db_session, model) == set()


async def test_with_no_model_words_are_still_found(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await remove_ai_configuration(db_session)
    await write(client, world, source, said("1", WORD))
    assert await conversation_embeddings.embed_missing(db_session) == 0
    assert len(await refs(client, world, "author", WORD, mode="hybrid")) == 1
