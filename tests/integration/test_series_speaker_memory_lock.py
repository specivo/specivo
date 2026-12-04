"""A hand speaker mapping in a meeting of a series decides the series' speaker memory under the series' row lock.

The mapping locks the meeting's series before the meeting (the order
``materialise`` uses), checks under that lock that the mapper may still open
the series, and only then writes the memory row and decides whether a guest
the memory no longer names is pruned. So:

- a series made restricted (without the mapper) by a transaction that is
  still open makes the mapping wait; once it commits, the mapping is saved
  (the mapper still opens the meeting) but nothing is remembered;
- a series made restricted meanwhile, while the mapper keeps their sight of
  it, prunes the guest the memory stops naming (the restricted series no
  longer shows them to the whole project);
- a ``materialise`` holding the series' lock while it waits for the meeting's
  lock and a mapping in that meeting queue instead of deadlocking.

The transactions run on real connections with committed data, so the tests
are ``serial`` and remove their rows at the end. Each interleaving is forced:
one side is held at a known point and the other is seen waiting on a lock
(``pg_locks``) before the first goes on.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Speaker
from specivo.conversations.schemas.speaker import SpeakerMappingIn
from specivo.models.meeting import ExternalParticipant, Meeting
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesSpeaker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.meeting_series import MeetingSeriesCreate, SeriesRecurrence
from specivo.services import meeting_series_service
from specivo.services.meeting_series_service import MeetingSeriesService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: The test fails rather than hangs if a lock is never released or never waited on.
TIMEOUT = 20
FIRST = datetime(2026, 12, 7, 3, 0, tzinfo=UTC)
LABEL = "Team lead"


@dataclass
class Cast:
    project: Project
    author: User
    mapper: User
    series_id: int
    meeting_id: int
    conversation_id: int
    speaker_id: int


async def _user(session: AsyncSession, project: Project, role: Role, login: str) -> User:
    user = UserFactory.build(login=login, display_name=login, status="active")
    session.add(user)
    await session.flush()
    member = Member(user_id=user.id, project_id=project.id)
    session.add(member)
    await session.flush()
    session.add(MemberRole(member_id=member.id, role_id=role.id))
    return user


@pytest_asyncio.fixture
async def cast(db_engine: AsyncEngine) -> AsyncIterator[Cast]:
    """A series (open to the project) by ``author``, its first meeting, and one unmapped speaker in it.

    The keys carry a random suffix, so rows a killed run left behind never block the next one.
    """
    tag = uuid.uuid4().hex[:6]
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = ProjectFactory.build(key=f"SML{tag.upper()}", identifier=f"sml-{tag}", name=f"SML {tag}")
        session.add(project)
        await session.flush()
        session.add(EnabledModule(project_id=project.id, name="meetings"))
        role = Role(
            name=f"SML Editor {tag}",
            permissions=["view_issues", "view_meetings", "manage_meetings"],
            builtin=0,
            issues_visibility="default",
        )
        session.add(role)
        await session.flush()
        author = await _user(session, project, role, f"sml_author_{tag}")
        mapper = await _user(session, project, role, f"sml_mapper_{tag}")
        await session.flush()
        service = MeetingSeriesService()
        series = await service.create(
            session,
            project,
            MeetingSeriesCreate(
                name="Weekly planning",
                dtstart=FIRST,
                timezone="UTC",
                duration_minutes=30,
                recurrence=SeriesRecurrence(freq="weekly", byday=["MO"]),
            ),
            author,
        )
        meeting, _created = await service.materialise(session, project, series, FIRST, author)
        speaker = Speaker(conversation_id=meeting.conversation_id, label=LABEL, label_normalized="team lead")
        session.add(speaker)
        await session.commit()
        ids = Cast(project, author, mapper, series.id, meeting.id, meeting.conversation_id, speaker.id)
        role_id = role.id
    try:
        yield ids
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(Conversation).where(Conversation.project_id == ids.project.id))
            await session.execute(delete(Meeting).where(Meeting.project_id == ids.project.id))
            await session.execute(delete(MeetingSeries).where(MeetingSeries.project_id == ids.project.id))
            await session.execute(delete(ExternalParticipant).where(ExternalParticipant.project_id == ids.project.id))
            members = select(Member.id).where(Member.project_id == ids.project.id)
            await session.execute(delete(MemberRole).where(MemberRole.member_id.in_(members)))
            await session.execute(delete(Member).where(Member.project_id == ids.project.id))
            await session.execute(delete(EnabledModule).where(EnabledModule.project_id == ids.project.id))
            await session.execute(delete(Role).where(Role.id == role_id))
            people = [ids.author.id, ids.mapper.id]
            await session.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id.in_(people)))
            await session.execute(delete(User).where(User.id.in_(people)))
            await session.execute(delete(Project).where(Project.id == ids.project.id))
            await session.commit()


async def _pid(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)


async def _waits_on_a_lock(engine: AsyncEngine, pid: int, task: asyncio.Task[Any]) -> None:
    """Return once backend *pid* waits for a lock; fail when *task* ends first or after :data:`TIMEOUT`."""
    async with engine.connect() as conn:
        for _ in range(TIMEOUT * 20):
            waiting = await conn.scalar(
                text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted"), {"pid": pid}
            )
            if waiting:
                return
            if task.done():
                task.result()  # a failed mapping shows its own error
                pytest.fail("the speaker mapping finished without waiting for the series' lock")
            await asyncio.sleep(0.05)
    pytest.fail(f"backend {pid} never waited on a lock")


async def _settled(*tasks: asyncio.Task[Any]) -> list[Any]:
    """The results of *tasks*, each awaited even when one fails, so none outlives the test's cleanup."""
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), TIMEOUT)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


async def _map(engine: AsyncEngine, cast: Cast, actor: User, data: SpeakerMappingIn, pid: asyncio.Future[int]) -> str:
    """The speaker mapping route's service call in a transaction of its own, committed."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        pid.set_result(await _pid(session))
        conversation = await conversations.get(session, cast.conversation_id)
        await conversations.SpeakerService().map(session, conversation, cast.speaker_id, data, actor)
        await session.commit()
        return "mapped"


async def _memory(engine: AsyncEngine, cast: Cast) -> list[tuple[int | None, int | None]]:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(MeetingSeriesSpeaker.user_id, MeetingSeriesSpeaker.external_participant_id).where(
                MeetingSeriesSpeaker.series_id == cast.series_id
            )
        )
        return [(u, e) for u, e in rows.all()]


async def _speaker_user(engine: AsyncEngine, cast: Cast) -> int | None:
    async with AsyncSession(engine) as session:
        return await session.scalar(select(Speaker.user_id).where(Speaker.id == cast.speaker_id))


async def _restrict_held(engine: AsyncEngine, cast: Cast, holding: asyncio.Event, go: asyncio.Event) -> None:
    """Make the series restricted (to its author) in a transaction held open until *go*, then commit."""
    async with AsyncSession(engine) as session:
        await session.execute(
            update(MeetingSeries).where(MeetingSeries.id == cast.series_id).values(visibility="participants")
        )
        holding.set()
        await go.wait()
        await session.commit()


async def test_a_mapper_who_loses_the_series_meanwhile_maps_the_speaker_but_writes_no_memory(
    db_engine: AsyncEngine, cast: Cast
) -> None:
    """The series turns restricted without the mapper: the mapping waits, is saved, and nothing is remembered."""
    holding, go = asyncio.Event(), asyncio.Event()
    restrict = asyncio.create_task(_restrict_held(db_engine, cast, holding, go))
    mapper_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    mapping: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(holding.wait(), TIMEOUT)
        data = SpeakerMappingIn(user_id=cast.author.id)
        mapping = asyncio.create_task(_map(db_engine, cast, cast.mapper, data, mapper_pid))
        await _waits_on_a_lock(db_engine, await asyncio.wait_for(mapper_pid, TIMEOUT), mapping)
    finally:
        go.set()
        _restricted, *outcome = await _settled(restrict, *([mapping] if mapping else []))

    assert outcome == ["mapped"]
    assert await _speaker_user(db_engine, cast) == cast.author.id
    assert await _memory(db_engine, cast) == []


async def test_a_series_deleted_meanwhile_leaves_the_mapping_without_memory(db_engine: AsyncEngine, cast: Cast) -> None:
    """The series is deleted while the mapping waits on its lock: the mapping is saved, the meeting keeps no series."""
    holding, go = asyncio.Event(), asyncio.Event()

    async def drop() -> None:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(MeetingSeries).where(MeetingSeries.id == cast.series_id))
            holding.set()
            await go.wait()
            await session.commit()

    deleting = asyncio.create_task(drop())
    author_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    mapping: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(holding.wait(), TIMEOUT)
        data = SpeakerMappingIn(user_id=cast.mapper.id)
        mapping = asyncio.create_task(_map(db_engine, cast, cast.author, data, author_pid))
        await _waits_on_a_lock(db_engine, await asyncio.wait_for(author_pid, TIMEOUT), mapping)
    finally:
        go.set()
        _deleted, *outcome = await _settled(deleting, *([mapping] if mapping else []))

    assert outcome == ["mapped"]
    assert await _speaker_user(db_engine, cast) == cast.mapper.id
    assert await _memory(db_engine, cast) == []
    async with AsyncSession(db_engine) as session:
        assert await session.scalar(select(Meeting.series_id).where(Meeting.id == cast.meeting_id)) is None


async def test_a_series_restricted_meanwhile_prunes_the_guest_its_memory_stops_naming(
    db_engine: AsyncEngine, cast: Cast
) -> None:
    """The series' author maps a remembered guest's label to a user while the series turns restricted.

    The memory stops naming the guest; the series is restricted by then, so
    the guest (named nowhere else) is pruned rather than left "in no meeting"
    for the whole project to see.
    """
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        guest = ExternalParticipant(project_id=cast.project.id, name="Somchai Prasert", created_by_id=cast.author.id)
        session.add(guest)
        await session.flush()
        session.add(
            MeetingSeriesSpeaker(
                series_id=cast.series_id, label_normalized="team lead", external_participant_id=guest.id
            )
        )
        await session.commit()
        guest_id = guest.id
    holding, go = asyncio.Event(), asyncio.Event()
    restrict = asyncio.create_task(_restrict_held(db_engine, cast, holding, go))
    author_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    mapping: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(holding.wait(), TIMEOUT)
        data = SpeakerMappingIn(user_id=cast.mapper.id)
        mapping = asyncio.create_task(_map(db_engine, cast, cast.author, data, author_pid))
        await _waits_on_a_lock(db_engine, await asyncio.wait_for(author_pid, TIMEOUT), mapping)
    finally:
        go.set()
        _restricted, *outcome = await _settled(restrict, *([mapping] if mapping else []))

    assert outcome == ["mapped"]
    assert await _memory(db_engine, cast) == [(cast.mapper.id, None)]
    async with AsyncSession(db_engine) as session:
        assert await session.get(ExternalParticipant, guest_id) is None


async def test_materialising_and_a_speaker_mapping_queue_on_the_series_instead_of_deadlocking(
    db_engine: AsyncEngine, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``materialise`` (cancel) holds the series and waits before the meeting's lock; a mapping waits on the series.

    Both finish: the meeting is cancelled, the speaker mapped and remembered.
    A mapping that took the meeting's lock first and the series' lock after
    it would wait for ``materialise`` while ``materialise`` waits for it.
    """
    locked, go = asyncio.Event(), asyncio.Event()
    real = meeting_series_service.lock_meeting

    async def held(session: AsyncSession, meeting: Meeting) -> None:
        locked.set()
        await go.wait()
        await real(session, meeting)

    monkeypatch.setattr(meeting_series_service, "lock_meeting", held)

    async def cancel() -> str:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            series = await session.get(MeetingSeries, cast.series_id)
            project = await session.get(Project, cast.project.id)
            assert series is not None and project is not None
            meeting, created = await MeetingSeriesService().materialise(
                session, project, series, FIRST, cast.author, cancel=True
            )
            await session.commit()
            return f"{meeting.status} created={created}"

    materialise = asyncio.create_task(cancel())
    author_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    mapping: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(locked.wait(), TIMEOUT)
        data = SpeakerMappingIn(user_id=cast.mapper.id)
        mapping = asyncio.create_task(_map(db_engine, cast, cast.author, data, author_pid))
        await _waits_on_a_lock(db_engine, await asyncio.wait_for(author_pid, TIMEOUT), mapping)
    finally:
        go.set()
        outcomes = await _settled(materialise, *([mapping] if mapping else []))

    assert outcomes == ["cancelled created=False", "mapped"]
    assert await _speaker_user(db_engine, cast) == cast.mapper.id
    assert await _memory(db_engine, cast) == [(cast.mapper.id, None)]
