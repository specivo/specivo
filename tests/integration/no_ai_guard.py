"""A guard for journeys that must run with no AI at all: any call to an embedding model or an AI provider fails.

``fail_on_ai_call`` replaces the entry points that reach a model: the embedding service, the OpenAI-compatible
chat client (its constructor and ``complete``). A call raises at once and is also recorded, because code that
catches the error would hide it: a journey ends with ``assert guard.calls == []``.
"""

from __future__ import annotations

from typing import Any

import pytest


class AiCallGuard:
    """The calls that reached a model during a test."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def refuse(self, name: str) -> Any:
        def fail(*_args: object, **_kwargs: object) -> Any:
            self.calls.append(name)
            raise AssertionError(f"{name} called: this journey runs with no AI configured")

        return fail


@pytest.fixture
def fail_on_ai_call(monkeypatch: pytest.MonkeyPatch) -> AiCallGuard:
    guard = AiCallGuard()
    for target in (
        "specivo.services.embedding_service.EmbeddingService.generate_embedding",
        "specivo.services.embedding_service.EmbeddingService.embed_source",
        "specivo.services.llm_client.OpenAICompatibleClient.__init__",
        "specivo.services.llm_client.OpenAICompatibleClient.complete",
    ):
        monkeypatch.setattr(target, guard.refuse(target.rsplit(".", 2)[-2] + "." + target.rsplit(".", 1)[-1]))
    return guard
