"""What core keeps of a meeting's transcript goes when the transcript expires.

Registered with ``conversations.register_expired``, so it runs in the
transaction that deletes the passages (conversation retention). Passage
links, decision sources and action items are cleared with their excerpts
(``passage_link_hooks.excerpts_removed``). Left are:

- the mentions of glossary terms and concepts in the passages;
- once no passage of the meeting is left: its transcript status (``none``
  again), the proposals nobody accepted, and the quotes of the others.

The meeting itself, its summary, decisions and action items stay: people
wrote or accepted them. Chats keep nothing like it.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, update

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.concept import ConceptMention
from specivo.models.meeting import TRANSCRIPT_NONE, Meeting
from specivo.models.meeting_proposal import STATUS_ACCEPTED, MeetingProposal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def lock_meetings(session: AsyncSession, conversation_ids: Collection[int]) -> None:
    """The meetings before their conversations, the order an import and a deletion lock them in."""
    mine = select(Meeting.id).where(id_in(Meeting.conversation_id, conversation_ids))
    await session.execute(mine.order_by(Meeting.id).with_for_update())


async def forget_expired(
    session: AsyncSession, conversation_ids: Collection[int], emptied: Collection[int], upper: uuid.UUID
) -> None:
    """Passages before *upper* of the conversations went; those of *emptied* have none left."""
    unsynced = {"synchronize_session": False}
    meetings = select(Meeting.id).where(id_in(Meeting.conversation_id, conversation_ids))
    await session.execute(
        delete(ConceptMention)
        .where(ConceptMention.source_meeting_id.in_(meetings), ConceptMention.source_passage_id < upper)
        .execution_options(**unsynced)
    )
    if not emptied:
        return
    done = list(
        await session.scalars(
            select(Meeting.id)
            .where(id_in(Meeting.conversation_id, emptied), Meeting.transcript_status != TRANSCRIPT_NONE)
            .order_by(Meeting.id)
        )
    )
    await session.execute(
        update(Meeting)
        .where(id_in(Meeting.id, done))
        .values(
            transcript_status=TRANSCRIPT_NONE,
            verified_by_id=None,
            verified_at=None,
            transcript_warning_counts=None,
            updated_at=Meeting.updated_at,
        )
        .execution_options(**unsynced)
    )
    of_meetings = id_in(MeetingProposal.meeting_id, done)
    await session.execute(
        delete(MeetingProposal)
        .where(of_meetings, MeetingProposal.status != STATUS_ACCEPTED)
        .execution_options(**unsynced)
    )
    await session.execute(
        update(MeetingProposal)
        .where(of_meetings, MeetingProposal.quote.is_not(None))
        .values(quote=None, updated_at=MeetingProposal.updated_at)
        .execution_options(**unsynced)
    )


conversations.register_expired(conversations.KIND_MEETING, lock_meetings, forget_expired)
