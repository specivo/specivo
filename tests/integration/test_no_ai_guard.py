"""The fail-on-AI-call helper: it fires on a model call and records it even if the caller swallows the error."""

from __future__ import annotations

import contextlib

import pytest

from specivo.services.embedding_service import EmbeddingService
from specivo.services.llm_client import OpenAICompatibleClient
from tests.integration.no_ai_guard import AiCallGuard, fail_on_ai_call  # noqa: F401

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def test_an_embedding_call_fails_and_is_recorded(fail_on_ai_call: AiCallGuard) -> None:  # noqa: F811
    with pytest.raises(AssertionError, match="no AI configured"):
        await EmbeddingService().generate_embedding(None, "text")  # type: ignore[call-arg, arg-type]
    assert fail_on_ai_call.calls == ["EmbeddingService.generate_embedding"]


async def test_a_swallowed_call_is_still_recorded(fail_on_ai_call: AiCallGuard) -> None:  # noqa: F811
    with contextlib.suppress(AssertionError):
        OpenAICompatibleClient()  # type: ignore[call-arg]
    assert fail_on_ai_call.calls == ["OpenAICompatibleClient.__init__"]
