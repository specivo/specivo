"""Query embeddings through Valkey: the API asks, the embeddings worker's threads answer.

Runs the real server threads against the test Valkey (each xdist worker has a
database of its own). The model is the deterministic mock, served here only
because the test starts the server with it, so the vector a query gets
through the worker can be compared with the one it gets in process.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator

import pytest
import redis

from specivo.core.config import get_settings
from specivo.models.search import EmbeddingModel
from specivo.services import query_embedding_relay, query_embedding_server
from specivo.services.embedding_service import EmbeddingService
from specivo.services.query_embedding_cache import embed_query
from specivo.services.query_embedding_relay import (
    ALIVE_KEY,
    MAX_QUEUED_REQUESTS,
    REQUESTS_KEY,
    build_request,
    embed_via_worker,
    seal,
)
from specivo.services.query_embedding_server import QueryEmbeddingServer, ServerOptions

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_QUERY = "release checklist for the mobile app"
_MOCK = frozenset({"mock"})


def _model() -> EmbeddingModel:
    return EmbeddingModel(
        id=41, name="mock-relay", provider="mock", model_name="mock-8", dimensions=8, query_prefix="query: "
    )


def _resolve(model_id: int) -> EmbeddingModel | None:
    return _model() if model_id == 41 else None


def _server(**options: object) -> QueryEmbeddingServer:
    fields: dict[str, object] = {"threads": 1, "poll_seconds": 1, "providers": _MOCK, **options}
    opts = ServerOptions(**fields)  # type: ignore[arg-type]
    return QueryEmbeddingServer(get_settings().redis_url, EmbeddingService().embed_sync, _resolve, opts)


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh health record and relay client per test (the client's socket timeout follows the setting)."""
    monkeypatch.setattr(query_embedding_relay, "_health", query_embedding_relay._Health())
    monkeypatch.setattr(query_embedding_relay, "_client", None)
    monkeypatch.setattr(query_embedding_relay, "_client_loop", None)
    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 2.0)


@pytest.fixture
def sync_valkey() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.delete(ALIVE_KEY, REQUESTS_KEY)
    yield client
    client.delete(ALIVE_KEY, REQUESTS_KEY)
    client.close()


def _wait_alive(client: redis.Redis) -> None:
    deadline = time.monotonic() + 5
    while not client.exists(ALIVE_KEY):
        assert time.monotonic() < deadline, "the server did not announce itself"
        time.sleep(0.01)


@pytest.fixture
def server(sync_valkey: redis.Redis) -> Iterator[QueryEmbeddingServer]:
    srv = _server()
    srv.start()
    _wait_alive(sync_valkey)
    yield srv
    srv.stop(timeout=10)


async def test_the_worker_answers_with_the_in_process_vector(server: QueryEmbeddingServer) -> None:
    model = _model()
    expected = EmbeddingService().embed_sync(_QUERY, model, intent="query")
    vector = await embed_via_worker(_QUERY, model)
    assert vector == pytest.approx(expected, abs=1e-6)
    await query_embedding_relay.close_relay()


async def test_the_text_never_sits_in_valkey_in_the_clear(
    sync_valkey: redis.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_valkey.set(ALIVE_KEY, "1", ex=10)  # announced, but nobody takes requests
    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 0.2)
    await embed_via_worker(_QUERY, _model())
    queued = sync_valkey.lrange(REQUESTS_KEY, 0, -1)
    assert len(queued) == 1
    assert "mobile app" not in queued[0]


async def test_the_cache_sits_in_front_of_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repeated query is answered from the cache and never reaches the worker."""
    monkeypatch.setattr(get_settings(), "search_query_embedding_cache_seconds", 300)
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")
    model = _model()
    model.provider = "local"  # only a local model goes to the worker
    asked: list[str] = []

    async def counting(text: str, m: EmbeddingModel, *, wait_seconds: float | None = None) -> list[float] | None:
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


async def test_a_silent_worker_times_out_and_the_request_expires(
    sync_valkey: redis.Redis, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 0.3)
    sync_valkey.set(ALIVE_KEY, "1", ex=10)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="specivo.services.query_embedding_relay"):
        assert await embed_via_worker(_QUERY, _model()) is None
    assert 0.25 <= time.monotonic() - started < 2
    assert "did not answer" in caplog.text
    assert _QUERY not in caplog.text
    assert 0 < sync_valkey.ttl(REQUESTS_KEY) <= 1 + query_embedding_relay.REQUEST_LIST_GRACE_SECONDS


async def test_the_request_list_is_bounded(sync_valkey: redis.Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query_embedding_relay, "MAX_QUEUED_REQUESTS", 3)
    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 0.05)
    sync_valkey.set(ALIVE_KEY, "1", ex=10)
    for _ in range(6):
        await embed_via_worker(_QUERY, _model())
    assert sync_valkey.llen(REQUESTS_KEY) == 3
    assert MAX_QUEUED_REQUESTS == 256


async def test_an_error_reply_is_not_a_healthy_worker(
    sync_valkey: redis.Redis, caplog: pytest.LogCaptureFixture
) -> None:
    """A worker that answers with an error code is reported, with the code, and rate-limited."""
    srv = QueryEmbeddingServer(
        get_settings().redis_url,
        lambda *_a, **_k: None,  # the model's files are missing there
        _resolve,
        ServerOptions(threads=1, poll_seconds=1, providers=_MOCK),
    )
    srv.start()
    try:
        _wait_alive(sync_valkey)
        with caplog.at_level(logging.INFO, logger="specivo.services.query_embedding_relay"):
            for _ in range(3):
                assert await embed_via_worker(_QUERY, _model()) is None
    finally:
        srv.stop(timeout=10)
    assert caplog.text.count("gave no vector for a search query (unavailable)") == 1
    assert "answers search query embeddings again" not in caplog.text


async def test_a_valkey_that_stops_answering_is_a_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The exchange is bounded even when Valkey accepts the connection and then says nothing."""

    async def stuck(*_args: object) -> object:
        import asyncio

        await asyncio.sleep(30)
        return None

    monkeypatch.setattr(get_settings(), "search_query_embedding_timeout_seconds", 0.2)
    monkeypatch.setattr(query_embedding_relay, "_exchange", stuck)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="specivo.services.query_embedding_relay"):
        assert await embed_via_worker(_QUERY, _model()) is None
    assert time.monotonic() - started < 2
    assert "did not answer" in caplog.text


def test_a_request_past_its_deadline_is_dropped(sync_valkey: redis.Redis) -> None:
    srv = _server(threads=0)
    rid = "a" * 32
    sync_valkey.lpush(REQUESTS_KEY, build_request(rid, _QUERY, _model(), time.time() - 1))
    assert srv.serve_once(sync_valkey) is True
    assert sync_valkey.exists(f"qembed:reply:{rid}") == 0
    assert sync_valkey.exists(ALIVE_KEY) == 1


def test_a_reply_expires_with_the_deadline(sync_valkey: redis.Redis) -> None:
    srv = _server(threads=0)
    rid = "b" * 32
    sync_valkey.lpush(REQUESTS_KEY, build_request(rid, _QUERY, _model(), time.time() + 2))
    assert srv.serve_once(sync_valkey) is True
    assert sync_valkey.llen(f"qembed:reply:{rid}") == 1
    assert 0 < sync_valkey.ttl(f"qembed:reply:{rid}") <= 3


def test_an_unsealed_request_gets_no_answer(sync_valkey: redis.Redis) -> None:
    srv = _server(threads=0)
    sync_valkey.lpush(REQUESTS_KEY, '{"v": 2, "id": "' + "c" * 32 + '", "text": "x"}')
    assert srv.serve_once(sync_valkey) is True
    assert sync_valkey.exists("qembed:reply:" + "c" * 32) == 0


def test_a_failing_thread_keeps_serving(sync_valkey: redis.Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected error in one request is logged and the thread serves the next."""
    monkeypatch.setattr(query_embedding_server, "RETRY_SECONDS", 0.05)
    calls = {"n": 0}
    real = query_embedding_server.parse_request

    def flaky(raw: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(raw)

    monkeypatch.setattr(query_embedding_server, "parse_request", flaky)
    srv = _server()
    srv.start()
    try:
        _wait_alive(sync_valkey)
        rid1, rid2 = "d" * 32, "e" * 32
        sync_valkey.lpush(REQUESTS_KEY, build_request(rid1, _QUERY, _model(), time.time() + 5))
        sync_valkey.lpush(REQUESTS_KEY, build_request(rid2, _QUERY, _model(), time.time() + 5))
        popped = sync_valkey.blpop([f"qembed:reply:{rid2}"], timeout=5)
    finally:
        srv.stop(timeout=10)
    assert popped is not None
    assert calls["n"] >= 2


def test_the_server_waits_for_a_usable_model(sync_valkey: redis.Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    """No alive key while the warm-up says the model cannot run; announced once it can."""
    monkeypatch.setattr(query_embedding_server, "WARM_UP_RETRY_SECONDS", 0.1)
    answers = iter([False, False, True])
    order: list[str] = []

    def warm_up() -> bool:
        order.append("announced too early" if sync_valkey.exists(ALIVE_KEY) else "checked")
        return next(answers)

    srv = _server(warm_up=warm_up)
    srv.start()
    try:
        _wait_alive(sync_valkey)
    finally:
        srv.stop(timeout=10)
    assert order == ["checked", "checked", "checked"]


def test_stop_shares_one_deadline(sync_valkey: redis.Redis) -> None:
    srv = QueryEmbeddingServer(
        get_settings().redis_url,
        EmbeddingService().embed_sync,
        _resolve,
        ServerOptions(threads=3, poll_seconds=5, providers=_MOCK),
    )
    srv.start()
    _wait_alive(sync_valkey)
    started = time.monotonic()
    srv.stop(timeout=0.3)
    assert time.monotonic() - started < 1.0


def test_a_sealed_message_round_trips_through_valkey(sync_valkey: redis.Redis) -> None:
    sync_valkey.set("qembed:test", seal({"a": 1}), ex=5)
    stored = sync_valkey.get("qembed:test")
    assert stored is not None
    assert query_embedding_relay.unseal(stored) == {"a": 1}
