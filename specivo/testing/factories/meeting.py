"""factory_boy factories for meetings, external participants, speakers and passages.

``project_id`` must be overridden with a real project id. A meeting built
here bypasses ``MeetingService.create``: give it a ``number`` that is unique
in its project (the factory's sequence is) and remember that the project's
``meeting_sequence`` is not advanced. A meeting needs its conversation
(``meetings.conversation_id``, schema ``conv``): :func:`add_meeting` creates
both, mirroring the roster as the service does.

Usage::

    meeting = await add_meeting(db, project_id=project.id, author_id=author.id, visibility="participants")
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import factory
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.conversation import KIND_MEETING, Conversation
from specivo.conversations.models.passage import Passage, Speaker, normalize_label
from specivo.models.meeting import ExternalParticipant, Meeting


class MeetingFactory(factory.Factory):
    class Meta:
        model = Meeting

    project_id = 1
    number = factory.Sequence(lambda n: n + 1)
    title = factory.Sequence(lambda n: f"Planning meeting {n}")
    starts_at = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    ends_at = None
    timezone = "UTC"
    location = None
    status = "scheduled"
    transcript_status = "none"
    visibility = "project"
    author_id = None


class ExternalParticipantFactory(factory.Factory):
    class Meta:
        model = ExternalParticipant

    project_id = 1
    name = factory.Sequence(lambda n: f"Guest {n}")
    email = None
    organisation = None


class SpeakerFactory(factory.Factory):
    """An unmapped speaker label; override ``conversation_id``."""

    class Meta:
        model = Speaker

    conversation_id = 1
    label = factory.Sequence(lambda n: f"Speaker {n}")
    label_normalized = factory.LazyAttribute(lambda o: normalize_label(o.label))


class PassageFactory(factory.Factory):
    """A passage of a meeting's conversation; override ``conversation_id``, ``project_id`` and ``number``.

    Built here it bypasses ``TranscriptService``: the conversation's
    ``passage_sequence`` is not advanced, so give numbers above it.
    """

    class Meta:
        model = Passage

    kind = KIND_MEETING
    conversation_id = 1
    project_id = 1
    occurred_at = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    id = factory.LazyAttribute(lambda o: uuid7_at(o.occurred_at))
    text_origin = "transcription"
    number = factory.Sequence(lambda n: n + 1)
    position = factory.LazyAttribute(lambda o: o.number)
    speaker_id = None
    start_ms = None
    end_ms = None
    text = factory.Sequence(lambda n: f"Passage text {n}.")


async def add_meeting(db: AsyncSession, **values: Any) -> Meeting:
    """A meeting built by :class:`MeetingFactory` with *values*, and its conversation, flushed.

    The conversation is numbered like the meeting, and its members mirror the
    author (participants added later need ``MeetingService.sync_conversation_access``).
    """
    meeting: Meeting = MeetingFactory.build(**values)
    conversation = Conversation(
        kind=KIND_MEETING,
        project_id=meeting.project_id,
        number=meeting.number,
        author_id=meeting.author_id,
        access="members" if meeting.visibility == "participants" else "project",
    )
    db.add(conversation)
    await db.flush()
    meeting.conversation_id = conversation.id
    db.add(meeting)
    await db.flush()
    from specivo.services.meeting_conversation import sync_access

    await sync_access(db, meeting)
    return meeting


def conversation_id_of(meeting_id: Any) -> Any:
    """SQL for the conversation id of meeting *meeting_id*, for tests that read the passage tables directly."""
    from sqlalchemy import select

    from specivo.testing.cross_schema_guard import TEST_READ

    # A test's read across the boundary, on purpose: the harness guard lets statements with this mark pass.
    return select(Meeting.conversation_id).prefix_with(TEST_READ).where(Meeting.id == meeting_id).scalar_subquery()
