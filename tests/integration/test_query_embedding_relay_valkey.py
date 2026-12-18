"""Query embeddings through Valkey: the API asks, the embeddings worker's threads answer.

Runs the real server threads against the test Valkey (each xdist worker has a
database of its own). The model is the deterministic mock, so the vector a
query gets through the worker can be compared with the one it gets in
process.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator

import pytest
import redis

from specivo.core.config import get_settings
from specivo.models.search import EmbeddingModel
from specivo.services import query_embedding_relay
from specivo.services.embedding_service import EmbeddingService
from specivo.services.query_embedding_cache import embed_query
from specivo.services.query_embedding_relay import (
    ALIVE_KEY,
    REQUESTS_KEY,
    build_request,
    embed_via_worker,
)
from specivo.services.query_embedding_server import QueryEmbeddingServer

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_QUERY = "release checklist for the mobile app"


def _model() -> EmbeddingModel:
    return EmbeddingModel(
        id=41, name="mock-relay", provider="mock", model_name="mock-8", dimensions=8, query_prefix="query: "
    )


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query_embedding_relay, "_health", query_embedding_relay._Health())
    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 2.0)


@pytest.fixture
def sync_valkey() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.delete(ALIVE_KEY, REQUESTS_KEY)
    yield client
    client.delete(ALIVE_KEY, REQUESTS_KEY)
    client.close()


@pytest.fixture
def server(sync_valkey: redis.Redis) -> Iterator[QueryEmbeddingServer]:
    srv = QueryEmbeddingServer(get_settings().redis_url, EmbeddingService().embed_sync, threads=1, poll_seconds=1)
    srv.start()
    deadline = time.monotonic() + 5
    while not sync_valkey.exists(ALIVE_KEY):
        assert time.monotonic() < deadline, "the server did not announce itself"
        time.sleep(0.01)
    yield srv
    srv.stop(timeout=10)


async def test_the_worker_answers_with_the_in_process_vector(server: QueryEmbeddingServer) -> None:
    model = _model()
    expected = EmbeddingService().embed_sync(_QUERY, model, intent="query")
    vector = await embed_via_worker(_QUERY, model)
    assert vector == pytest.approx(expected, abs=1e-6)


async def test_the_cache_sits_in_front_of_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repeated query is answered from the cache and never reaches the worker."""
    monkeypatch.setattr(get_settings(), "search_query_embedding_cache_seconds", 300)
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")
    model = _model()
    model.provider = "local"  # only a local model goes to the worker
    asked: list[str] = []

    async def counting(text: str, m: EmbeddingModel) -> list[float] | None:
        asked.append(text)
        return EmbeddingService().embed_sync(text, _model(), intent="query")

    monkeypatch.setattr(query_embedding_relay, "embed_via_worker", counting)
    first = await embed_query(EmbeddingService(), _QUERY, model)
    second = await embed_query(EmbeddingService(), f"  {_QUERY} ", model)
    assert first == pytest.approx(second)
    assert len(asked) == 1


async def test_no_worker_means_no_wait(sync_valkey: redis.Redis, caplog: pytest.LogCaptureFixture) -> None:
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="specivo.services.query_embedding_relay"):
        assert await embed_via_worker(_QUERY, _model()) is None
    assert time.monotonic() - started < 0.5
    assert "No embeddings worker" in caplog.text
    assert _QUERY not in caplog.text
    # Nothing was queued: the text did not go to Valkey.
    assert sync_valkey.llen(REQUESTS_KEY) == 0


async def test_a_silent_worker_times_out_and_the_request_expires(
    sync_valkey: redis.Redis, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 0.3)
    sync_valkey.set(ALIVE_KEY, "1", ex=10)  # announced, but nobody takes requests
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="specivo.services.query_embedding_relay"):
        assert await embed_via_worker(_QUERY, _model()) is None
    assert 0.25 <= time.monotonic() - started < 2
    assert "did not answer" in caplog.text
    assert _QUERY not in caplog.text
    # The request holding the text expires a few seconds after the last push.
    assert 0 < sync_valkey.ttl(REQUESTS_KEY) <= 1 + query_embedding_relay.REQUEST_LIST_GRACE_SECONDS


async def test_a_warning_is_not_repeated_while_the_state_lasts(
    sync_valkey: redis.Redis, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="specivo.services.query_embedding_relay"):
        for _ in range(3):
            await embed_via_worker(_QUERY, _model())
    assert caplog.text.count("No embeddings worker") == 1


def test_a_request_past_its_deadline_is_dropped(sync_valkey: redis.Redis) -> None:
    srv = QueryEmbeddingServer(get_settings().redis_url, EmbeddingService().embed_sync, threads=0)
    sync_valkey.lpush(REQUESTS_KEY, build_request("late", _QUERY, _model(), time.time() - 1))
    assert srv.serve_once(sync_valkey) is True
    assert sync_valkey.exists("qembed:reply:late") == 0
    assert sync_valkey.exists(ALIVE_KEY) == 1


def test_an_answered_reply_expires(sync_valkey: redis.Redis) -> None:
    srv = QueryEmbeddingServer(get_settings().redis_url, EmbeddingService().embed_sync, threads=0)
    sync_valkey.lpush(REQUESTS_KEY, build_request("fresh", _QUERY, _model(), time.time() + 5))
    assert srv.serve_once(sync_valkey) is True
    assert sync_valkey.llen("qembed:reply:fresh") == 1
    assert 0 < sync_valkey.ttl("qembed:reply:fresh") <= 30


def test_the_warm_up_runs_before_the_server_announces_itself(sync_valkey: redis.Redis) -> None:
    order: list[str] = []

    def warm_up() -> None:
        time.sleep(0.2)
        order.append("loaded" if not sync_valkey.exists(ALIVE_KEY) else "announced too early")

    srv = QueryEmbeddingServer(
        get_settings().redis_url, EmbeddingService().embed_sync, warm_up=warm_up, threads=1, poll_seconds=1
    )
    srv.start()
    try:
        deadline = time.monotonic() + 5
        while not sync_valkey.exists(ALIVE_KEY):
            assert time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        srv.stop(timeout=10)
    assert order == ["loaded"]
