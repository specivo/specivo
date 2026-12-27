"""What other features plug into chat ingest.

- **After a batch** (:data:`AfterIngest`): called once per batch that stored
  or changed messages, in its transaction and under the conversation's row
  lock, with what was stored and what got a new text. For the rule that finds
  requests and for the search index. ``mode`` is ``backfill`` for old history,
  which opens no requests.
- **The retention floor** (:data:`RetentionFloor`): the time before which a
  conversation keeps nothing; an older message is ``dropped``. The latest
  floor of those registered counts; none registered: everything is kept.

Until a feature registers, nothing happens.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation


@dataclass(frozen=True, slots=True)
class IngestedMessage:
    """A message a batch stored or changed."""

    passage_id: uuid.UUID
    number: int
    occurred_at: datetime


#: ``(session, conversation, stored, updated, mode)``.
AfterIngest = Callable[
    [AsyncSession, Conversation, Sequence[IngestedMessage], Sequence[IngestedMessage], str], Awaitable[None]
]
#: ``(session, conversation)``: the oldest time kept, or None.
RetentionFloor = Callable[[AsyncSession, Conversation], Awaitable[datetime | None]]

_after_ingest: list[AfterIngest] = []
_floors: list[RetentionFloor] = []


def register_after_ingest(hook: AfterIngest) -> None:
    if hook not in _after_ingest:
        _after_ingest.append(hook)


def register_retention_floor(hook: RetentionFloor) -> None:
    if hook not in _floors:
        _floors.append(hook)


async def after_ingest(
    session: AsyncSession,
    conversation: Conversation,
    stored: Sequence[IngestedMessage],
    updated: Sequence[IngestedMessage],
    mode: str,
) -> None:
    ports.ensure_core()
    for hook in tuple(_after_ingest):
        await hook(session, conversation, stored, updated, mode)


async def retention_floor(session: AsyncSession, conversation: Conversation) -> datetime | None:
    ports.ensure_core()
    floors = [await hook(session, conversation) for hook in tuple(_floors)]
    return max((floor for floor in floors if floor is not None), default=None)
