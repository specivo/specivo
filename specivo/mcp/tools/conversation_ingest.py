"""MCP tool of the ``conversations`` toolset that stores chat messages, for an agent that sits in a chat.

The same call as ``POST /conversation-sources/{id}/chats/{chat}/events/``,
with the same checks in the same order (the source's own service account,
its call limit, which both share, then the chat) and the same results.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.conversations.schemas.ingest import EXTERNAL_ID_MAX, MAX_BODY_BYTES
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.ingest_contract import too_deep
from specivo.core.rate_limit import RateLimiter
from specivo.mcp.tools.conversations import log_call
from specivo.mcp.untrusted import one_line_strings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: Events in one call.
MCP_MAX_EVENTS = 100
MODES = ("live", "backfill")


async def _ingest_messages(
    session: AsyncSession, user: User, source_id: int, external_chat_id: str, events: list[dict[str, Any]], mode: str
) -> str:
    """Store a batch of events, one result per event, as JSON; see ``specivo_ingest_messages``."""
    source = await conversations.open_source_for_sender(session, source_id, user, active=False)
    await _admit(source.id)
    _check(external_chat_id, events, mode)
    chat = await conversations.open_chat_for_events(session, source, external_chat_id, user)
    project_id = chat.project_id
    out = await conversations.ingest_events(session, source_id, external_chat_id, events, mode, user)
    await log_call(
        session,
        user,
        "ingest_messages",
        project_id,
        ref=out.ref,
        op="ingest",
        source_id=source_id,
        mode=mode,
        events=len(events),
    )
    return json.dumps(one_line_strings(out.model_dump(mode="json", exclude_none=True)), ensure_ascii=False)


async def _admit(source_id: int) -> None:
    """429 once the source has spent its calls of this minute, over REST and MCP together."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    limiter = RateLimiter("conversation_ingest", settings.conversation_ingest_rate_limit_per_minute, 60)
    allowed, _left, retry_after = await limiter.check(f"source:{source_id}")
    if not allowed:
        raise AppError(
            code="rate_limit_exceeded",
            message=f"Too many calls for this source. Try again in {retry_after} second(s).",
            status_code=429,
            details={"retry_after": retry_after},
        )


def _check(external_chat_id: str, events: list[dict[str, Any]], mode: str) -> None:
    if not 1 <= len(external_chat_id) <= EXTERNAL_ID_MAX or not external_chat_id.isprintable():
        raise ValidationError(message="external_chat_id is not a chat's id", field="external_chat_id")
    if mode not in MODES:
        raise ValidationError(message="mode is live or backfill", field="mode")
    if len(events) > MCP_MAX_EVENTS:
        raise ValidationError(message=f"A call holds at most {MCP_MAX_EVENTS} events", field="events")
    if too_deep(events):
        raise ValidationError(message="The events are nested too deeply", field="events")
    # The size it has over REST. A lone surrogate is no error here: its event is answered "invalid".
    if len(json.dumps(events, ensure_ascii=False).encode("utf-8", "surrogatepass")) > MAX_BODY_BYTES:
        raise ValidationError(message=f"The events are larger than {MAX_BODY_BYTES} bytes", field="events")
