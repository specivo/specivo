"""The query embedding exchange between the API and the embeddings worker, without Valkey.

The worker must embed a query with the model and prefix of its own database
row, and the API must refuse a vector of any other model, so vectors of two
models are never ranked against each other. Requests and replies are sealed
with ``SECRET_KEY``: the text is never in Valkey in the clear, and nobody
without the key can answer.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from specivo.core import after_commit, secret_box
from specivo.core.config import Settings, get_settings
from specivo.core.constants import MAX_QUERY_CHARS
from specivo.core.statement_timeout import RequestClass, request_class
from specivo.models.search import EmbeddingModel
from specivo.services import embedding_service, query_embedding_relay
from specivo.services.embedding_service import EmbeddingService
from specivo.services.query_embedding_relay import (
    SEAL_PURPOSE,
    build_request,
    embed_query_text,
    pack_vector,
    parse_reply,
    seal,
    unpack_vector,
    unseal,
)
from specivo.services.query_embedding_server import SERVED_PROVIDERS, ModelDirectory, answer, parse_request
from specivo.tasks import EMBEDDING_QUEUE
from specivo.tasks import embeddings as embedding_tasks

pytestmark = pytest.mark.unit

_SECRET_QUERY = "quarterly budget for the Bangkok office"
_REQUEST_ID = "0123456789abcdef0123456789abcdef"


def _model(**overrides: object) -> EmbeddingModel:
    fields: dict[str, object] = {
        "id": 7,
        "name": "e5-small",
        "provider": "local",
        "model_name": "multilingual-e5-small",
        "dimensions": 3,
        "query_prefix": None,
        "passage_prefix": None,
    }
    fields.update(overrides)
    return EmbeddingModel(**fields)


def _directory(*models: EmbeddingModel):
    rows = {m.id: m for m in models}
    return rows.get


def _round_trip(asked: EmbeddingModel, embed, known: EmbeddingModel | None = None, providers=SERVED_PROVIDERS):
    request = parse_request(build_request(_REQUEST_ID, _SECRET_QUERY, asked, time.time() + 3))
    assert request is not None
    reply = seal(answer(request, embed, _directory(known or asked), providers))
    return parse_reply(reply, asked, _REQUEST_ID)


# ---------------------------------------------------------------------------
# Sealing
# ---------------------------------------------------------------------------


def test_the_request_does_not_carry_the_text_in_the_clear() -> None:
    raw = build_request(_REQUEST_ID, _SECRET_QUERY, _model(), 123.5)
    assert "Bangkok" not in raw
    assert "multilingual" not in raw


def test_the_seal_has_its_own_key() -> None:
    token = seal({"x": 1})
    with pytest.raises(secret_box.SecretUnreadableError):
        secret_box.decrypt(token, "oidc-client-secret")
    assert secret_box.decrypt(token, SEAL_PURPOSE) == '{"x": 1}'


def test_a_message_sealed_with_another_key_is_refused() -> None:
    other = secret_box.encrypt('{"v": 2}', SEAL_PURPOSE, secret_key="another-secret-key-of-at-least-32-bytes!!")
    assert unseal(other) is None
    assert unseal("plain text") is None


def test_an_unsealed_reply_cannot_inject_a_vector() -> None:
    import json

    forged = json.dumps(
        {
            "v": 2,
            "id": _REQUEST_ID,
            "model_id": 7,
            "model_name": "multilingual-e5-small",
            "dimensions": 3,
            "vector": pack_vector([1.0, 0.0, 0.0]),
        }
    )
    assert parse_reply(forged, _model(), _REQUEST_ID).vector is None


def test_a_reply_to_another_request_is_refused() -> None:
    reply = seal(
        {
            "v": 2,
            "id": "f" * 32,
            "model_id": 7,
            "model_name": "multilingual-e5-small",
            "dimensions": 3,
            "vector": pack_vector([1.0, 0.0, 0.0]),
        }
    )
    assert parse_reply(reply, _model(), _REQUEST_ID).error == "unreadable"


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


def test_a_request_names_the_model_searched() -> None:
    request = parse_request(build_request(_REQUEST_ID, "hello", _model(), 123.5))
    assert request is not None
    assert (request.request_id, request.deadline, request.text) == (_REQUEST_ID, 123.5, "hello")
    assert (request.model_id, request.model_name, request.dimensions) == (7, "multilingual-e5-small", 3)
    assert request.reply_key == f"qembed:reply:{_REQUEST_ID}"


def test_a_long_query_is_cut_and_an_oversized_request_refused() -> None:
    request = parse_request(build_request(_REQUEST_ID, "x" * (MAX_QUERY_CHARS + 500), _model(), 1.0))
    assert request is not None and len(request.text) == MAX_QUERY_CHARS
    oversized = seal(
        {
            "v": 2,
            "id": _REQUEST_ID,
            "deadline": 1.0,
            "text": "x" * (MAX_QUERY_CHARS + 1),
            "model": {"id": 7, "model_name": "multilingual-e5-small", "dimensions": 3},
        }
    )
    assert parse_request(oversized) is None


@pytest.mark.parametrize(
    "model",
    [
        {"id": 7, "model_name": "../../etc/passwd", "dimensions": 3},
        {"id": 7, "model_name": "multilingual-e5-small", "dimensions": 0},
        {"id": "seven", "model_name": "multilingual-e5-small", "dimensions": 3},
        {},
    ],
    ids=["path in the name", "no size", "bad id", "no model"],
)
def test_a_request_with_bad_model_fields_is_refused(model: dict[str, object]) -> None:
    raw = seal({"v": 2, "id": _REQUEST_ID, "deadline": 1.0, "text": "q", "model": model})
    assert parse_request(raw) is None


@pytest.mark.parametrize(
    "raw",
    ["not sealed", seal({}), seal({"v": 1, "id": _REQUEST_ID})],
    ids=["not sealed", "empty", "old version"],
)
def test_an_unreadable_request_is_none(raw: str) -> None:
    assert parse_request(raw) is None


def test_the_reply_lives_until_the_deadline() -> None:
    request = parse_request(build_request(_REQUEST_ID, "q", _model(), 1000.0))
    assert request is not None
    assert request.reply_ttl(998.5) == 3
    assert request.reply_ttl(2000.0) == 1


def test_vectors_pack_as_float32() -> None:
    packed = pack_vector([0.5, -0.25, 1.0])
    assert unpack_vector(packed, 3) == [0.5, -0.25, 1.0]
    assert unpack_vector(packed, 4) is None
    assert unpack_vector("%%%", 3) is None


# ---------------------------------------------------------------------------
# The worker's answer
# ---------------------------------------------------------------------------


def test_the_worker_embeds_with_the_prefix_of_its_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    fake = SimpleNamespace(is_available=lambda: True, encode=lambda text: seen.append(text) or [0.0, 0.6, 0.8])
    monkeypatch.setattr(embedding_service, "get_local_embedder", lambda name: fake)

    reply = _round_trip(_model(), EmbeddingService().embed_sync)

    assert reply.vector == pytest.approx([0.0, 0.6, 0.8])
    # The same prefix the indexing path pairs with "passage: " for this model family.
    assert seen == [f"query: {_SECRET_QUERY}"]


def test_the_vector_matches_the_in_process_one() -> None:
    model = _model(provider="mock", model_name="mock-3")
    in_process = EmbeddingService().embed_sync(_SECRET_QUERY, model, intent="query")
    reply = _round_trip(model, EmbeddingService().embed_sync, providers=frozenset({"mock"}))
    assert reply.vector == pytest.approx(in_process, abs=1e-6)


def test_the_mock_provider_is_not_served_in_production() -> None:
    reply = _round_trip(_model(provider="mock", model_name="mock-3"), EmbeddingService().embed_sync)
    assert (reply.vector, reply.error) == (None, "unsupported_provider")


@pytest.mark.parametrize(
    ("known", "error"),
    [
        (None, "unknown_model"),
        (_model(model_name="another-model"), "other_model"),
        (_model(dimensions=4), "other_model"),
        (_model(provider="hosted"), "unsupported_provider"),
    ],
    ids=["unknown row", "other model", "other size", "hosted provider"],
)
def test_the_worker_trusts_its_own_row(known: EmbeddingModel | None, error: str) -> None:
    request = parse_request(build_request(_REQUEST_ID, _SECRET_QUERY, _model(), time.time() + 3))
    assert request is not None
    rows = {} if known is None else {7: known}
    reply = answer(request, lambda *_a, **_k: [1.0, 0.0, 0.0], rows.get)
    assert reply["error"] == error


def test_a_model_that_cannot_run_answers_no_vector() -> None:
    assert _round_trip(_model(), lambda *_a, **_k: None).error == "unavailable"
    assert _round_trip(_model(), lambda *_a, **_k: [1.0, 0.0]).error == "wrong_size"


def test_a_failing_model_answers_an_error_without_the_query(caplog: pytest.LogCaptureFixture) -> None:
    def broken(text: str, *_a: object, **_k: object) -> list[float]:
        raise RuntimeError(f"cannot embed {text}")

    with caplog.at_level(logging.DEBUG):
        reply = _round_trip(_model(), broken)
    assert reply.error == "failed"
    assert _SECRET_QUERY not in caplog.text


def test_the_model_directory_caches_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[int] = []
    directory = ModelDirectory(fetch=lambda model_id: fetched.append(model_id) or _model(id=model_id))
    assert directory.get(7) is directory.get(7)
    assert fetched == [7]


def test_the_missing_model_warning_is_rate_limited(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(embedding_service, "_missing_warned_at", {})
    monkeypatch.setattr(
        embedding_service, "get_local_embedder", lambda _name: SimpleNamespace(is_available=lambda: False)
    )
    with caplog.at_level(logging.WARNING, logger="specivo.services.embedding_service"):
        for _ in range(5):
            assert EmbeddingService().embed_sync("q", _model(), intent="query") is None
    assert caplog.text.count("is not available") == 1


# ---------------------------------------------------------------------------
# The API's check of the reply
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "other",
    [{"id": 8}, {"model_name": "another-model"}, {"dimensions": 4}],
    ids=["other row", "other model", "other size"],
)
def test_a_reply_for_another_model_is_refused(other: dict[str, object]) -> None:
    answered_by = _model(**other)
    reply = seal(
        {
            "v": 2,
            "id": _REQUEST_ID,
            "model_id": answered_by.id,
            "model_name": answered_by.model_name,
            "dimensions": answered_by.dimensions,
            "vector": pack_vector([1.0] * answered_by.dimensions),
        }
    )
    assert parse_reply(reply, _model(), _REQUEST_ID).error == "other_model"


# ---------------------------------------------------------------------------
# Where a query is embedded
# ---------------------------------------------------------------------------


@pytest.fixture
def paths(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    worker = AsyncMock(return_value=[1.0, 0.0, 0.0])
    local = AsyncMock(return_value=[0.0, 1.0, 0.0])
    monkeypatch.setattr(query_embedding_relay, "embed_via_worker", worker)
    monkeypatch.setattr(EmbeddingService, "generate_embedding", local)
    return SimpleNamespace(worker=worker, local=local)


def test_the_worker_is_the_default() -> None:
    assert Settings.model_fields["search_query_embedder"].default == "worker"


async def test_a_local_model_is_asked_of_the_worker(paths: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")
    released: list[bool] = []

    async def release() -> bool:
        released.append(True)
        return True

    assert await embed_query_text(EmbeddingService(), "q", _model(), before_wait=release) == [1.0, 0.0, 0.0]
    paths.local.assert_not_called()
    assert released == [True]
    assert paths.worker.await_args.kwargs["wait_seconds"] is None


async def test_a_search_holding_its_connection_waits_less(
    paths: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An anonymous reader (inside its savepoint) cannot give its connection back, so it waits at most a second."""
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")

    async def held() -> bool:
        return False

    await embed_query_text(EmbeddingService(), "q", _model(), before_wait=held)
    assert paths.worker.await_args.kwargs["wait_seconds"] == query_embedding_relay.HELD_CONNECTION_WAIT_SECONDS


def _read_session(**state: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "new": (),
        "dirty": (),
        "deleted": (),
        "info": {},
        "in_transaction": lambda: True,
        "in_nested_transaction": lambda: False,
        "commit": AsyncMock(return_value=None),
        **state,
    }
    return SimpleNamespace(**fields)


@pytest.mark.parametrize(
    ("state", "released"),
    [
        ({}, True),
        ({"new": ("row",)}, False),
        ({"dirty": ("row",)}, False),
        ({"deleted": ("row",)}, False),
        ({"info": {"specivo.after_commit.flushed_writes": True}}, False),
        ({"info": {"queued-work": ["item"]}}, False),
    ],
    ids=["clean read", "pending insert", "pending update", "pending delete", "flushed writes", "after-commit work"],
)
async def test_a_read_with_writes_keeps_its_connection(
    state: dict[str, object], released: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Committing early must never write, nor start after-commit work before the request is done."""
    monkeypatch.setattr(after_commit, "_queues", [SimpleNamespace(key="queued-work")])
    session = _read_session(**state)
    with request_class(RequestClass.READ):
        assert await query_embedding_relay.release_read_connection(session) is released  # type: ignore[arg-type]
    assert session.commit.await_count == (1 if released else 0)


async def test_replica_search_releases_its_connection_and_bounds_wait_for_primary(paths, monkeypatch):
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")
    primary = _read_session()
    replica = _read_session(info={"specivo.primary_session": primary})
    with request_class(RequestClass.READ):
        await embed_query_text(
            EmbeddingService(), "q", _model(), before_wait=query_embedding_relay.connection_release(replica)
        )
    replica.commit.assert_awaited_once()
    primary.commit.assert_not_awaited()
    assert paths.worker.await_args.kwargs["wait_seconds"] == query_embedding_relay.HELD_CONNECTION_WAIT_SECONDS


async def test_the_query_is_capped_before_it_leaves(paths: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")
    await embed_query_text(EmbeddingService(), "y" * 5000, _model())
    assert len(paths.worker.call_args.args[0]) == MAX_QUERY_CHARS


async def test_local_mode_embeds_in_process(paths: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "search_query_embedder", "local")
    assert await embed_query_text(EmbeddingService(), "q", _model()) == [0.0, 1.0, 0.0]
    paths.worker.assert_not_called()


async def test_the_mock_provider_never_leaves_the_process(
    paths: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "search_query_embedder", "worker")
    await embed_query_text(EmbeddingService(), "q", _model(provider="mock"))
    paths.worker.assert_not_called()


# ---------------------------------------------------------------------------
# Which worker serves, and how
# ---------------------------------------------------------------------------


def _worker(*queues: str, pool: object = None) -> SimpleNamespace:
    amqp = SimpleNamespace(queues=SimpleNamespace(consume_from=dict.fromkeys(queues)))
    return SimpleNamespace(app=SimpleNamespace(amqp=amqp), pool_cls=pool)


@pytest.mark.parametrize(
    ("sender", "mode"),
    [
        (_worker(EMBEDDING_QUEUE), "eager"),
        (_worker("celery", EMBEDDING_QUEUE), "lazy"),
        (_worker("celery"), None),
        (object(), None),
    ],
    ids=["embeddings worker", "worker of both", "general worker", "unknown"],
)
def test_only_the_worker_of_the_embedding_queue_serves_queries(
    sender: object, mode: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embedding_tasks, "_query_serve_mode", "stale")
    embedding_tasks._note_query_embedding_role(sender=sender)
    assert embedding_tasks._query_serve_mode == mode


@pytest.mark.parametrize(
    ("pool", "warns"),
    [("prefork", False), ("solo", False), ("threads", True), ("celery.concurrency.gevent:TaskPool", True)],
)
def test_a_pool_that_cannot_serve_is_named(
    pool: str, warns: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(embedding_tasks, "_query_serve_mode", None)
    with caplog.at_level(logging.WARNING, logger="specivo.tasks.embeddings"):
        embedding_tasks._note_query_embedding_role(sender=_worker(EMBEDDING_QUEUE, pool=pool))
    assert ("does not answer search query embeddings" in caplog.text) is warns


def test_a_worker_that_does_not_serve_starts_no_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedding_tasks, "_query_serve_mode", None)
    monkeypatch.setattr(embedding_tasks, "_query_server", None)
    embedding_tasks._start_query_embedding_server()
    assert embedding_tasks._query_server is None


@pytest.mark.parametrize(("usable", "load", "loaded"), [(True, True, 1), (True, False, 0), (False, True, 0)])
def test_the_warm_up_loads_only_in_the_dedicated_worker(
    usable: bool, load: bool, loaded: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import query_embedding_server

    calls: list[str] = []
    monkeypatch.setattr(query_embedding_server, "run_with_session", lambda _work: _model())
    monkeypatch.setattr(EmbeddingService, "is_model_usable", lambda self, m: usable)
    monkeypatch.setattr(EmbeddingService, "embed_sync", lambda self, text, m, intent: calls.append(text))
    assert embedding_tasks._warm_up_default_model(load=load) is usable
    assert len(calls) == loaded


def test_unreadable_requests_are_warned_about_once_a_minute(caplog: pytest.LogCaptureFixture) -> None:
    from specivo.services.query_embedding_server import QueryEmbeddingServer

    server = QueryEmbeddingServer("redis://unused", EmbeddingService().embed_sync, lambda _id: None)
    with caplog.at_level(logging.WARNING, logger="specivo.services.query_embedding_server"):
        for _ in range(5):
            server._warn_unreadable()
    assert sum("cannot read" in r.getMessage() for r in caplog.records) == 1
