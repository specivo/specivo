"""What other features plug into chat ingest.

- **After new messages** (:data:`AfterIngest`): called once per batch that
  stored messages, in its transaction and under the conversation's row lock.
  For the search index. ``mode`` is ``backfill`` for old history.
- **After a change** (:data:`AfterChange`): the same, once per batch or per
  change by a person, with the messages whose words changed (an edit, also of
  an attachment's text; a redaction), or whose sender or thread did, and those deleted. A deleted message
  keeps its passage, whose text reads ``[deleted]``; what was derived from it
  has to go in the same transaction. A message can be new and changed in one
  batch: the new ones are announced first.
- **The retention floor** (:data:`RetentionFloor`): the time before which a
  conversation keeps nothing; an older message is ``dropped``. The latest
  floor of those registered counts; none registered: everything is kept.

Until a feature registers, nothing happens. The requests of a chat follow its
messages without a hook (``request_tracking``): they need the reactions and
who sent the batch too.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage


@dataclass(frozen=True, slots=True)
class IngestedMessage:
    """A message that was stored, changed or deleted."""

    passage_id: uuid.UUID
    number: int
    occurred_at: datetime

    @classmethod
    def of(cls, passage: Passage) -> Self:
        return cls(passage.id, passage.number, passage.occurred_at)


#: ``(session, conversation, stored, mode)``.
AfterIngest = Callable[[AsyncSession, Conversation, Sequence[IngestedMessage], str], Awaitable[None]]
#: ``(session, conversation, changed, removed)``.
AfterChange = Callable[
    [AsyncSession, Conversation, Sequence[IngestedMessage], Sequence[IngestedMessage]], Awaitable[None]
]
#: ``(session, conversation)``: the oldest time kept, or None.
RetentionFloor = Callable[[AsyncSession, Conversation], Awaitable[datetime | None]]

_after_ingest: list[AfterIngest] = []
_after_change: list[AfterChange] = []
_floors: list[RetentionFloor] = []


def register_after_ingest(hook: AfterIngest) -> None:
    if hook not in _after_ingest:
        _after_ingest.append(hook)


def register_after_change(hook: AfterChange) -> None:
    if hook not in _after_change:
        _after_change.append(hook)


def register_retention_floor(hook: RetentionFloor) -> None:
    if hook not in _floors:
        _floors.append(hook)


async def after_ingest(
    session: AsyncSession, conversation: Conversation, stored: Sequence[IngestedMessage], mode: str
) -> None:
    if not stored:
        return
    ports.ensure_core()
    for hook in tuple(_after_ingest):
        await hook(session, conversation, stored, mode)


async def after_change(
    session: AsyncSession,
    conversation: Conversation,
    changed: Sequence[IngestedMessage] = (),
    removed: Sequence[IngestedMessage] = (),
) -> None:
    if not changed and not removed:
        return
    ports.ensure_core()
    for hook in tuple(_after_change):
        await hook(session, conversation, changed, removed)


async def retention_floor(session: AsyncSession, conversation: Conversation) -> datetime | None:
    ports.ensure_core()
    floors = [await hook(session, conversation) for hook in tuple(_floors)]
    return max((floor for floor in floors if floor is not None), default=None)
