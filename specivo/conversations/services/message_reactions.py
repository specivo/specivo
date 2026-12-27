"""Reactions to chat messages: one state per speaker and emoji, whatever order its events arrive in."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.message import PassageReaction
from specivo.conversations.models.passage import Passage


async def react(
    session: AsyncSession, passage: Passage, speaker_id: int, emoji: str, *, active: bool, at: datetime
) -> bool | None:
    """Add the reaction, or take it back: whether that changed it; None when a later event was here first.

    The time of the last event is kept also for a reaction taken back, so
    the same events give the same state in any order. Of two at the same time
    (platforms count in seconds) the one that takes it back wins.
    """
    row = await session.get(PassageReaction, (passage.kind, passage.id, speaker_id, emoji), populate_existing=True)
    if row is None:
        session.add(
            PassageReaction(
                kind=passage.kind,
                passage_id=passage.id,
                speaker_id=speaker_id,
                emoji=emoji,
                conversation_id=passage.conversation_id,
                active=active,
                changed_at=at,
            )
        )
        await session.flush()
        return active
    if at < row.changed_at or (at == row.changed_at and active and not row.active):
        return None
    changed = row.active != active
    row.active, row.changed_at = active, at
    await session.flush()
    return changed


async def reacted(
    session: AsyncSession, passage: Passage, speaker_ids: Collection[int], emoji: str, at: datetime
) -> int | None:
    """Which of *speaker_ids*, the retired speakers of one account, an event *at* that time is about.

    The one that has the reaction on the message now, or whose last event is not older than this one.
    """
    return await session.scalar(
        select(PassageReaction.speaker_id)
        .where(
            PassageReaction.kind == passage.kind,
            PassageReaction.passage_id == passage.id,
            PassageReaction.speaker_id.in_(speaker_ids),
            PassageReaction.emoji == emoji,
            or_(PassageReaction.active, PassageReaction.changed_at >= at),
        )
        .order_by(PassageReaction.active.desc(), PassageReaction.changed_at.desc())
        .limit(1)
    )


async def remove(session: AsyncSession, passage: Passage) -> None:
    await session.execute(
        delete(PassageReaction).where(PassageReaction.kind == passage.kind, PassageReaction.passage_id == passage.id)
    )


async def by_passage(
    session: AsyncSession, kind: str, passage_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, dict[str, list[int]]]:
    """The speakers of each emoji of *passage_ids*, first reaction first; passages without any are left out."""
    if not passage_ids:
        return {}
    rows = await session.execute(
        select(PassageReaction.passage_id, PassageReaction.emoji, PassageReaction.speaker_id)
        .where(
            PassageReaction.kind == kind,
            PassageReaction.passage_id.in_(sorted(passage_ids)),
            PassageReaction.active,
        )
        .order_by(PassageReaction.changed_at, PassageReaction.speaker_id, PassageReaction.emoji)
    )
    found: dict[uuid.UUID, dict[str, list[int]]] = defaultdict(dict)
    for passage_id, emoji, speaker_id in rows.all():
        found[passage_id].setdefault(emoji, []).append(speaker_id)
    return dict(found)
