"""What every background run with a project's own model shares: reading its JSON answer, and recording its usage."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.ai_provider import ProjectAiProvider
    from specivo.models.user import User


class AnswerRejectedError(Exception):
    """The answer is not one JSON object of the expected shape."""


def json_body(raw: str) -> Any:
    """The JSON of an answer, also from a fenced block; :class:`AnswerRejectedError` when it is none."""
    text = raw.strip()
    if text.startswith("```"):
        # A fenced block: ```json ... ```
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    try:
        return json.loads(text)
    except ValueError, RecursionError:
        raise AnswerRejectedError("The answer is not JSON") from None


@dataclass(frozen=True, slots=True)
class UsageOf:
    """What the usage of a feature is recorded under: the AI tool, the client name, and its part of the key."""

    tool: str
    client: str
    key: str


async def record_usage(
    session: AsyncSession,
    feature: UsageOf,
    project_id: int,
    user: User,
    provider: ProjectAiProvider,
    input_tokens: int,
    output_tokens: int,
) -> None:
    """Add one call to the *feature*'s usage of today, in *user*'s name (one entry per project, model and UTC day)."""
    from specivo.services.ai_usage_service import SYSTEM_KEY_PREFIX, AiUsageInput, AiUsageService

    now = datetime.now(UTC)
    model_tag = hashlib.sha256(f"{provider.provider}/{provider.model}".encode()).hexdigest()[:16]
    data = AiUsageInput(
        tool=feature.tool,
        model=provider.model,
        provider=provider.provider,
        usage_date=now.date(),
        tokens={"input": input_tokens, "output": output_tokens},
        request_count=1,
        ended_at=now,
        project_id=project_id,
        attribution_method="explicit",
        client_name=feature.client,
        idempotency_key=f"{SYSTEM_KEY_PREFIX}{feature.key}:{project_id}:{model_tag}:{now.date().isoformat()}",
        unattended=True,
    )
    await AiUsageService().record_system_usage(session, user, data)
