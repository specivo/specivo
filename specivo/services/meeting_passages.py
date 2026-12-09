"""The passages that outcomes name (decisions, action items, glossary mentions), found in their own meeting.

An outcome stores its meeting (a foreign key) and its passage by id only
(the passages are in schema ``conv``; read through the conversations
facade). A passage counts only while it is in that meeting's transcript: a
stale or drifted id shows nothing, and never a passage of another meeting.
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
