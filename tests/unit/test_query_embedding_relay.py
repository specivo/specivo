"""The query embedding exchange between the API and the embeddings worker, without Valkey.

The worker must embed a query with the model and prefix the API asked for,
and the API must refuse a vector of any other model, so vectors of two
models are never ranked against each other.
"""

from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from specivo.core.config import Settings, get_settings
from specivo.models.search import EmbeddingModel
from specivo.services import embedding_service, query_embedding_relay
from specivo.services.embedding_service import EmbeddingService
from specivo.services.query_embedding_relay import (
    build_request,
    embed_query_text,
    pack_vector,
    parse_reply,
    unpack_vector,
)
from specivo.services.query_embedding_server import answer, parse_request
from specivo.tasks import EMBEDDING_QUEUE
from specivo.tasks import embeddings as embedding_tasks

pytestmark = pytest.mark.unit

_SECRET_QUERY = "quarterly budget for the Bangkok office"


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


def _round_trip(model: EmbeddingModel, embed) -> list[float] | None:
    request = parse_request(build_request("abc", _SECRET_QUERY, model, time.time() + 3))
    assert request is not None
    return parse_reply(json.dumps(answer(request, embed)), model)


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------


def test_a_request_carries_the_model_exactly() -> None:
    model = _model(query_prefix="search: ", passage_prefix="doc: ")
    request = parse_request(build_request("r1", "hello", model, 123.5))
    assert request is not None
    assert (request.request_id, request.deadline, request.text) == ("r1", 123.5, "hello")
    assert request.reply_key == "qembed:reply:r1"
    got = request.model
    assert (got.id, got.name, got.provider, got.model_name, got.dimensions, got.query_prefix, got.passage_prefix) == (
        7,
        "e5-small",
        "local",
        "multilingual-e5-small",
        3,
        "search: ",
        "doc: ",
    )


@pytest.mark.parametrize("raw", ["not json", "{}", '{"v": 99, "id": "x"}', '{"v": 1, "id": "x", "model": {}}'])
def test_an_unreadable_request_is_none(raw: str) -> None:
    assert parse_request(raw) is None


def test_vectors_pack_as_float32() -> None:
    packed = pack_vector([0.5, -0.25, 1.0])
    assert unpack_vector(packed, 3) == [0.5, -0.25, 1.0]
    assert unpack_vector(packed, 4) is None
    assert unpack_vector("%%%", 3) is None


# ---------------------------------------------------------------------------
# The worker's answer
# ---------------------------------------------------------------------------


def test_the_worker_embeds_with_the_query_prefix_of_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    fake = SimpleNamespace(is_available=lambda: True, encode=lambda text: seen.append(text) or [0.0, 0.6, 0.8])
    monkeypatch.setattr(embedding_service, "get_local_embedder", lambda name: fake)

    vector = _round_trip(_model(), EmbeddingService().embed_sync)

    assert vector == pytest.approx([0.0, 0.6, 0.8])
    # The same prefix the indexing path pairs with "passage: " for this model family.
    assert seen == [f"query: {_SECRET_QUERY}"]


def test_the_vector_matches_the_in_process_one() -> None:
    model = _model(provider="mock", model_name="mock-3")
    in_process = EmbeddingService().embed_sync(_SECRET_QUERY, model, intent="query")
    assert _round_trip(model, EmbeddingService().embed_sync) == pytest.approx(in_process, abs=1e-6)


def test_a_model_that_cannot_run_answers_no_vector() -> None:
    assert _round_trip(_model(), lambda *_a, **_k: None) is None
    assert _round_trip(_model(provider="hosted"), lambda *_a, **_k: [1.0, 0.0, 0.0]) is None


def test_a_vector_of_the_wrong_size_is_not_sent() -> None:
    request = parse_request(build_request("r", _SECRET_QUERY, _model(), time.time() + 3))
    assert request is not None
    reply = answer(request, lambda *_a, **_k: [1.0, 0.0])
    assert reply["error"] == "mismatch"


def test_a_failing_model_answers_an_error_without_the_query(caplog: pytest.LogCaptureFixture) -> None:
    def broken(text: str, *_a: object, **_k: object) -> list[float]:
        raise RuntimeError(f"cannot embed {text}")

    request = parse_request(build_request("r", _SECRET_QUERY, _model(), time.time() + 3))
    assert request is not None
    with caplog.at_level(logging.DEBUG):
        reply = answer(request, broken)
    assert reply["error"] == "failed"
    assert _SECRET_QUERY not in caplog.text


# ---------------------------------------------------------------------------
# The API's check of the reply
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "other",
    [{"id": 8}, {"model_name": "another-model"}, {"dimensions": 4}],
    ids=["other row", "other model", "other size"],
)
def test_a_reply_for_another_model_is_refused(other: dict[str, object]) -> None:
    asked = _model()
    answered_by = _model(**other)
    reply = {
        "v": 1,
        "model_id": answered_by.id,
        "model_name": answered_by.model_name,
        "dimensions": answered_by.dimensions,
        "vector": pack_vector([1.0] * answered_by.dimensions),
    }
    assert parse_reply(json.dumps(reply), asked) is None


@pytest.mark.parametrize("raw", ["", "garbage", '{"v": 1, "error": "unavailable"}', "[]"])
def test_a_reply_without_a_vector_is_none(raw: str) -> None:
    assert parse_reply(raw, _model()) is None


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
    assert await embed_query_text(EmbeddingService(), "q", _model()) == [1.0, 0.0, 0.0]
    paths.local.assert_not_called()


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
# Which worker serves
# ---------------------------------------------------------------------------


def _worker(*queues: str) -> SimpleNamespace:
    return SimpleNamespace(
        app=SimpleNamespace(amqp=SimpleNamespace(queues=SimpleNamespace(consume_from=dict.fromkeys(queues))))
    )


@pytest.mark.parametrize(
    ("sender", "serves"),
    [
        (_worker(EMBEDDING_QUEUE), True),
        (_worker("celery", EMBEDDING_QUEUE), True),
        (_worker("celery"), False),
        (object(), False),
    ],
    ids=["embeddings worker", "worker of both", "general worker", "unknown"],
)
def test_only_the_worker_of_the_embedding_queue_serves_queries(
    sender: object, serves: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embedding_tasks, "_serves_query_embeddings", False)
    embedding_tasks._note_query_embedding_role(sender=sender)
    assert embedding_tasks._serves_query_embeddings is serves


def test_a_worker_that_does_not_serve_starts_no_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedding_tasks, "_serves_query_embeddings", False)
    monkeypatch.setattr(embedding_tasks, "_query_server", None)
    embedding_tasks._start_query_embedding_server()
    assert embedding_tasks._query_server is None
