"""The "no AI configured" level of a test, and a guard that fails the test when anything calls an AI.

Level 0 of the knowledge features means: no embedding model is the default, no project has an AI
provider, and nothing may call either. ``no_ai_instance`` builds that state for one test:

- it takes the default flag off every ``embedding_models`` row (``EmbeddingService.get_default_model``
  then answers None); the test's transaction rolls the change back, so the default row is restored;
- it deletes every project AI provider row (rolled back the same way);
- it makes the embedding service and the chat client fail the test on any call, and records each attempt.

``assert_no_ai_calls`` checks the record at the end of a test that swallows exceptions on its way
(a service that catches ``Exception`` would otherwise hide the guard's error).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_provider import ProjectAiProvider
from specivo.models.search import EmbeddingModel
from specivo.services.embedding_service import EmbeddingService


class AiCallError(AssertionError):
    """Raised by the guard: a code path reached an embedding model or an AI provider at level 0."""


@dataclass
class AiGuard:
    """What the guard saw: one entry per attempted call."""

    attempts: list[str] = field(default_factory=list)

    def refuse(self, what: str) -> Any:
        def _refused(*_args: object, **_kwargs: object) -> Any:
            self.attempts.append(what)
            raise AiCallError(f"{what} was called, but this test runs with no AI configured")

        return _refused

    def assert_none(self) -> None:
        assert not self.attempts, f"AI calls at level 0: {self.attempts}"  # noqa: S101


def install_guard(monkeypatch: pytest.MonkeyPatch) -> AiGuard:
    """Make every embedding call and every chat client construction fail (and be recorded)."""
    guard = AiGuard()
    monkeypatch.setattr(EmbeddingService, "generate_embedding", guard.refuse("EmbeddingService.generate_embedding"))
    monkeypatch.setattr(EmbeddingService, "generate_embeddings", guard.refuse("EmbeddingService.generate_embeddings"))
    monkeypatch.setattr(EmbeddingService, "embed_sync", guard.refuse("EmbeddingService.embed_sync"))
    monkeypatch.setattr(
        "specivo.services.query_embedding_relay.embed_via_worker",
        guard.refuse("query_embedding_relay.embed_via_worker"),
    )
    monkeypatch.setattr(
        "specivo.services.llm_client.OpenAICompatibleClient.__init__", guard.refuse("OpenAICompatibleClient")
    )
    return guard


async def remove_ai_configuration(db: AsyncSession) -> None:
    """No default embedding model and no project AI provider, in the caller's transaction."""
    await db.execute(update(EmbeddingModel).values(is_default=False))
    await db.execute(delete(ProjectAiProvider))
    await db.flush()
    assert await EmbeddingService().get_default_model(db) is None  # noqa: S101


@pytest_asyncio.fixture
async def no_ai_instance(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[AiGuard]:
    """Level 0 for one test; see the module docstring. Yields the guard, checked empty at teardown."""
    await remove_ai_configuration(db_session)
    guard = install_guard(monkeypatch)
    yield guard
    guard.assert_none()
