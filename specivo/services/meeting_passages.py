"""The passages and excerpts that outcomes name (glossary mentions; decisions, action items), in their own meeting.

An outcome stores its meeting (a foreign key) and its passage or excerpt by
id only (they are in schema ``conv``; read through the conversations
facade). One counts only while it is in that meeting's transcript: a stale or
drifted id shows nothing, and never a passage or excerpt of another meeting.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.models.meeting import Meeting

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.api import PassageRef


async def passages_in_meetings(
    session: AsyncSession, pairs: Iterable[tuple[int | None, uuid.UUID | None]]
) -> dict[uuid.UUID, PassageRef]:
    """For ``(meeting id, passage id)`` *pairs*: each passage that is in its meeting's transcript, by id."""
    home_of = {passage_id: meeting_id for meeting_id, passage_id in pairs if meeting_id and passage_id}
    if not home_of:
        return {}
    found = await conversations.passages_by_ids(session, set(home_of))
    conversation_of = dict(
        (
            await session.execute(
                select(Meeting.id, Meeting.conversation_id).where(Meeting.id.in_(set(home_of.values())))
            )
        ).all()
    )
    return {pid: ref for pid, ref in found.items() if conversation_of.get(home_of[pid]) == ref.conversation_id}


async def excerpts_in_meetings(
    session: AsyncSession, pairs: Iterable[tuple[int | None, int | None]]
) -> dict[int, conversations.ExcerptRef]:
    """For ``(meeting id, excerpt id)`` *pairs*: each excerpt that is of its meeting's transcript, by id."""
    home_of = {excerpt_id: meeting_id for meeting_id, excerpt_id in pairs if meeting_id and excerpt_id}
    if not home_of:
        return {}
    found = await conversations.excerpts_by_ids(session, set(home_of))
    conversation_of = dict(
        (
            await session.execute(
                select(Meeting.id, Meeting.conversation_id).where(Meeting.id.in_(set(home_of.values())))
            )
        ).all()
    )
    return {eid: ref for eid, ref in found.items() if conversation_of.get(home_of[eid]) == ref.conversation_id}
