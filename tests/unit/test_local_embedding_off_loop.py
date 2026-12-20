"""The local model runs off the event loop, and loads once when threads race for it.

An API process (in ``SEARCH_QUERY_EMBEDDER=local`` mode) embeds a search query
while it serves other requests: the encode must not block the loop, and two
first searches at once must not build two ONNX sessions.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from specivo.services import embedding_service, local_embedder
from specivo.services.embedding_service import EmbeddingService
from specivo.services.local_embedder import LocalEmbedder, get_local_embedder

pytestmark = pytest.mark.unit

_SLOW_SECONDS = 0.3


class _SlowEmbedder:
    """Blocks its thread like an ONNX inference does, then returns a fixed vector."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def is_available(self) -> bool:
        return True

    def encode(self, text: str) -> list[float]:
        time.sleep(_SLOW_SECONDS)
        self.texts.append(text)
        return [0.6, 0.8]


def _local_model() -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        name="e5",
        provider="local",
        model_name="multilingual-e5-small",
        dimensions=2,
        query_prefix=None,
        passage_prefix=None,
        fingerprint=None,
    )


async def test_the_loop_keeps_running_while_a_query_is_embedded(monkeypatch: pytest.MonkeyPatch) -> None:
    slow = _SlowEmbedder()
    monkeypatch.setattr(embedding_service, "get_local_embedder", lambda _name: slow)
    ticks = 0
    done = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    vector = await EmbeddingService().generate_embedding("deploy runbook", _local_model(), intent="query")
    done.set()
    await tick_task

    assert vector == [0.6, 0.8]
    # Blocking the loop for the whole encode would leave the ticker at one or two ticks.
    assert ticks >= 10
    # The e5 query prefix is still applied.
    assert slow.texts == ["query: deploy runbook"]


async def test_the_mock_provider_stays_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_thread(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the mock provider must not use a thread")

    monkeypatch.setattr(embedding_service.asyncio, "to_thread", no_thread)
    model = SimpleNamespace(provider="mock", model_name="mock-3", dimensions=3, query_prefix=None, passage_prefix=None)
    vector = await EmbeddingService().generate_embedding("x", model)
    assert vector is not None and len(vector) == 3


def test_concurrent_first_encodes_load_the_model_once(monkeypatch: pytest.MonkeyPatch) -> None:
    embedder = LocalEmbedder(model_name="multilingual-e5-small")
    loads: list[int] = []

    def slow_load() -> None:
        loads.append(threading.get_ident())
        time.sleep(0.2)
        embedder._tokenizer = MagicMock()
        embedder._session = MagicMock()

    monkeypatch.setattr(embedder, "_load", slow_load)
    start = threading.Barrier(4)

    def first_use() -> None:
        start.wait()
        embedder._ensure_loaded()

    threads = [threading.Thread(target=first_use) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(loads) == 1


def test_concurrent_lookups_share_one_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_embedder, "_embedder_cache", {})
    start = threading.Barrier(8)
    found: list[LocalEmbedder] = []

    def lookup() -> None:
        start.wait()
        found.append(get_local_embedder("race-model"))

    threads = [threading.Thread(target=lookup) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len({id(e) for e in found}) == 1
