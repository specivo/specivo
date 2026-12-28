"""Speaker mappings use the visibility that holds after the meeting lock is acquired."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.conversations import api as conversations
from specivo.conversations.schemas.speaker import SpeakerMappingIn
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesSpeaker
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.meeting import MeetingUpdate
from specivo.services import acting_principal, meeting_access, meeting_series_access
from specivo.services.meeting_service import MeetingService
from specivo.testing.factories.meeting import SpeakerFactory, add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.meeting_world import join
from tests.integration.project_purge_helpers import clean_conversations

pytestmark = [pytest.mark.integration, pytest.mark.serial]


@dataclass(frozen=True)
class Occurrence:
    meeting: Meeting
    series_id: int
    speaker_id: int
    actor_id: int


@pytest.fixture
async def occurrence(db_engine: AsyncEngine, change: str) -> AsyncIterator[Occurrence]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory.begin() as session:
        project = ProjectFactory.build(modules=("meetings",))
        actor = UserFactory.build(is_admin=change == "mapper-demoted")
        role = Role(name="Series memory race manager", permissions=["view_meetings", "manage_meetings"])
        session.add_all((project, actor, role))
        await session.flush()
        await join(session, actor, project, role)
        series = MeetingSeries(
            project_id=project.id,
            name="Weekly planning",
            title="Planning",
            dtstart=utcnow(),
            timezone="UTC",
            duration_minutes=30,
            recurrence={"freq": "weekly"},
            visibility="participants" if change == "mapper-demoted" else "project",
        )
        session.add(series)
        await session.flush()
        meeting = await add_meeting(
            session, project_id=project.id, author_id=actor.id, series_id=series.id, occurrence_at=series.dtstart
        )
        speaker = SpeakerFactory.build(conversation_id=meeting.conversation_id, label="Team lead")
        session.add(speaker)
        await session.flush()

    try:
        yield Occurrence(meeting, series.id, speaker.id, actor.id)
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Project).where(Project.id == project.id))
            await clean_conversations(session, project.id)
            await session.execute(delete(User).where(User.id == actor.id))
            await session.execute(delete(Role).where(Role.id == role.id))


@pytest.mark.parametrize("change", ["meeting-restricted", "mapper-demoted"])
async def test_series_memory_uses_visibility_after_the_meeting_lock(
    db_engine: AsyncEngine, occurrence: Occurrence, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    started = asyncio.Event()
    real_lock = meeting_access.lock_meeting

    async def lock(session: AsyncSession, row: Meeting) -> None:
        if session is writer:
            started.set()
        await real_lock(session, row)

    monkeypatch.setattr(meeting_access, "lock_meeting", lock)
    async with factory() as writer, factory() as editor:
        editor_actor = await editor.get_one(User, occurrence.actor_id)
        edited = await editor.get_one(Meeting, occurrence.meeting.id, with_for_update=True)
        if change == "meeting-restricted":
            restriction = MeetingUpdate(lock_version=edited.lock_version, visibility="participants")
            await MeetingService().update(editor, edited, restriction, editor_actor)
        else:
            editor_actor.is_admin = False
            await editor.flush()

        actor = await writer.get_one(User, occurrence.actor_id)
        series = await writer.get_one(MeetingSeries, occurrence.series_id)
        assert await meeting_series_access.is_visible(writer, series, actor)
        assert await writer.scalar(select(Meeting.visibility).where(Meeting.id == edited.id)) == "project"
        conversation = await conversations.get(writer, occurrence.meeting.conversation_id)
        with acting_principal.for_user(actor.id):
            mapping = asyncio.create_task(
                conversations.SpeakerService().map(
                    writer, conversation, occurrence.speaker_id, SpeakerMappingIn(user_id=actor.id), actor
                )
            )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert not mapping.done()
            await editor.commit()
            mapped = await asyncio.wait_for(mapping, timeout=5)
            assert mapped.user_id == actor.id and mapped.mapped_by == "person"
            await writer.commit()
            memory = select(MeetingSeriesSpeaker).where(MeetingSeriesSpeaker.series_id == series.id)
            assert await writer.scalar(memory) is None
        finally:
            if not mapping.done():
                mapping.cancel()
                with suppress(asyncio.CancelledError):
                    await mapping
