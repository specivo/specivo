"""Edits for the ``changed`` tests of the ref check: a transcript passage, and backdating what was edited.

Tests run in one transaction, where ``now()`` does not move, so an edit is
seen only against a time before it: the tests set ``updated_at`` far back
first and ask for changes since a time in between.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.conversations.schemas.transcript_review import PassageEditIn
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.services.meeting_conversation import conversation_of
from tests.integration.meeting_world import World

LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
SINCE = datetime(2021, 1, 1, tzinfo=UTC)


async def backdate(db: AsyncSession, meeting: Meeting | None = None, page: WikiPage | None = None) -> None:
    """Set the meeting's and the page's ``updated_at`` to ``LONG_AGO`` (the transcript keeps its own times)."""
    if meeting is not None:
        await db.execute(update(Meeting).where(Meeting.id == meeting.id).values(updated_at=LONG_AGO))
    if page is not None:
        await db.execute(update(WikiPage).where(WikiPage.id == page.id).values(updated_at=LONG_AGO))
    await db.commit()


async def edit_passage(db: AsyncSession, meeting: Meeting, number: int, actor: User) -> None:
    """Change the text of passage *number* of *meeting* through the transcript review service."""
    lock = await db.scalar(
        select(Passage.lock_version).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    conversation = await conversation_of(db, meeting)
    await TranscriptReviewService().edit(
        db, conversation, number, PassageEditIn(lock_version=int(lock or 0), text="An edited line."), actor
    )
    await db.commit()


async def meeting_by_number(db: AsyncSession, world: World, number: int) -> Meeting:
    """Meeting *number* of the world's project."""
    return (
        await db.execute(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    ).scalar_one()
