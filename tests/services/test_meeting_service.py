"""Meetings in the database: the visibility rule for every reader kind, constraints, cascades and events.

The visibility clause is checked for the six reader kinds (admin, author,
participant, member with ``view_meetings``, member without it, non-member)
on both visibilities, plus a project manager who is not a participant. The
events: creating a meeting writes notification rows for its user
participants only, and the live events carry ids, never the title, to the
meeting's readers only.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting, MeetingParticipant
from specivo.models.member import Member
from specivo.models.notification import Notification
from specivo.models.project import Project
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import user_topic
from specivo.schemas.meeting import MeetingCreate, MeetingUpdate, ParticipantIn
from specivo.services.meeting_service import MeetingService
from specivo.services.meeting_visibility import (
    is_visible,
    reader_ids,
    visible_ids,
)
from specivo.services.notification_render import render_notifications
from specivo.services.permission_service import clear_role_cache
from tests.integration.meeting_world import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_service = MeetingService()
TITLE = "Quarterly hiring plan"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MTS")


async def _create(db: AsyncSession, w: World, visibility: str, *people: str, title: str = TITLE) -> Meeting:
    data = MeetingCreate(
        title=title,
        starts_at=datetime(2026, 12, 3, 10, 0),
        timezone="Asia/Bangkok",
        visibility=visibility,  # type: ignore[arg-type]
        participants=[ParticipantIn(user_id=w.user(p).id) for p in people],
    )
    meeting = await _service.create(db, w.project, data, w.user("author"))
    await db.commit()
    return meeting


@pytest.mark.parametrize(
    ("reader", "project_visible", "restricted_visible"),
    [
        ("admin", True, True),
        ("author", True, True),
        ("participant", True, True),
        ("member", True, False),
        ("manager", True, False),
        ("issues_only", False, False),
        ("outsider", False, False),
    ],
)
async def test_visibility_rule(
    db_session: AsyncSession, world: World, reader: str, project_visible: bool, restricted_visible: bool
) -> None:
    open_meeting = await _create(db_session, world, "project", title="Open")
    restricted = await _create(db_session, world, "participants", "participant")
    user = world.user(reader)
    assert await is_visible(db_session, open_meeting, user) is project_visible
    assert await is_visible(db_session, restricted, user) is restricted_visible
    expected = {m.id for m, ok in ((open_meeting, project_visible), (restricted, restricted_visible)) if ok}
    assert await visible_ids(db_session, user, [open_meeting.id, restricted.id]) == expected
    assert (user.id in await reader_ids(db_session, restricted)) is restricted_visible
    assert (user.id in await reader_ids(db_session, open_meeting)) is project_visible


async def test_readers_hold_back_an_admin_agent_of_a_non_admin_person(db_session: AsyncSession, world: World) -> None:
    from tests.factories.user import ServiceAccountFactory

    restricted = await _create(db_session, world, "participants", "participant")
    agents = {
        name: ServiceAccountFactory.build(
            login=f"mts_{name}", status="active", is_admin=True, works_for_id=world.user(person).id
        )
        for name, person in (("held", "outsider"), ("kept", "admin"))
    }
    db_session.add_all(agents.values())
    await db_session.commit()

    readers = await reader_ids(db_session, restricted)

    assert agents["held"].id not in readers
    assert agents["kept"].id in readers


async def test_a_participant_who_leaves_the_project_keeps_the_row_but_loses_sight(
    db_session: AsyncSession, world: World
) -> None:
    restricted = await _create(db_session, world, "participants", "participant")
    participant = world.user("participant")
    await db_session.execute(
        delete(Member).where(Member.user_id == participant.id, Member.project_id == world.project.id)
    )
    await db_session.commit()
    clear_role_cache(db_session)
    rows = await db_session.scalar(
        select(func.count())
        .select_from(MeetingParticipant)
        .where(MeetingParticipant.meeting_id == restricted.id, MeetingParticipant.user_id == participant.id)
    )
    assert rows == 1
    assert not await is_visible(db_session, restricted, participant)


async def test_participant_row_names_exactly_one_person(db_session: AsyncSession, world: World) -> None:
    meeting = await _create(db_session, world, "project")
    from tests.factories.meeting import ExternalParticipantFactory

    guest = ExternalParticipantFactory.build(project_id=world.project.id)
    db_session.add(guest)
    await db_session.commit()
    for user_id, external_id in ((world.user("member").id, guest.id), (None, None)):
        with pytest.raises(IntegrityError):
            async with db_session.begin_nested():
                db_session.add(
                    MeetingParticipant(meeting_id=meeting.id, user_id=user_id, external_participant_id=external_id)
                )
                await db_session.flush()


async def test_ends_before_start_is_refused_by_the_database(db_session: AsyncSession, world: World) -> None:
    meeting = await _create(db_session, world, "project")
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            meeting.ends_at = datetime(2020, 1, 1, tzinfo=meeting.starts_at.tzinfo)
            await db_session.flush()


async def test_deleting_the_project_deletes_its_meetings(db_session: AsyncSession, world: World) -> None:
    meeting = await _create(db_session, world, "participants", "participant")
    meeting_id = meeting.id
    await db_session.execute(delete(Project).where(Project.id == world.project.id))
    await db_session.commit()
    assert await db_session.scalar(select(func.count()).select_from(Meeting).where(Meeting.id == meeting_id)) == 0
    assert (
        await db_session.scalar(
            select(func.count()).select_from(MeetingParticipant).where(MeetingParticipant.meeting_id == meeting_id)
        )
        == 0
    )


async def test_meeting_refs_are_read_by_the_registry() -> None:
    from specivo.services.entity_link_refs import RefError
    from specivo.services.entity_link_types import MEETING, parse_item_ref

    assert (parse_item_ref("meeting:ACME/12").project_key, parse_item_ref("meeting:ACME/12").key) == ("ACME", 12)
    assert parse_item_ref(" Meeting:acme/3 ").text == "meeting:ACME/3"
    for ref in ("meeting:ACME/0", "meeting:ACME", "meeting:/1"):
        with pytest.raises(RefError):
            parse_item_ref(ref)
    for ref in ("ACME-12", "wiki:ACME/x"):
        assert parse_item_ref(ref).type != MEETING


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


async def test_creating_notifies_user_participants_only_and_live_events_carry_ids(
    db_session: AsyncSession, world: World, realtime_recorder
) -> None:
    from specivo.services.meeting_service import MeetingService

    data = MeetingCreate(
        title=TITLE,
        starts_at=datetime(2026, 12, 3, 10, 0),
        timezone="Asia/Bangkok",
        visibility="participants",
        participants=[
            ParticipantIn(user_id=world.user("participant").id),
            ParticipantIn(user_id=world.user("author").id),
            ParticipantIn(external_name="Guest Speaker"),
        ],
    )
    meeting = await MeetingService().create(db_session, world.project, data, world.user("author"))
    await db_session.commit()

    rows = list((await db_session.execute(select(Notification).where(Notification.meeting_id == meeting.id))).scalars())
    assert [(r.user_id, r.kind, r.reason) for r in rows] == [(world.user("participant").id, "meeting", "participant")]
    assert TITLE not in str(rows[0].data)

    events = [e for e in realtime_recorder.flush() if e.type == MessageType.MEETING_CREATED]
    assert len(events) == 1
    event = events[0]
    assert TITLE not in str(event.to_channel_message())
    assert event.payload["meeting_id"] == meeting.id
    topics = set(event.topics)
    assert user_topic(world.user("participant").id) in topics
    assert user_topic(world.user("admin").id) in topics
    for outsider in ("member", "manager", "issues_only", "outsider"):
        assert user_topic(world.user(outsider).id) not in topics

    # The participant reads the title; once removed, the row says nothing about the meeting.
    [view] = await render_notifications(db_session, world.user("participant"), rows)
    assert view.accessible and view.title and view.subject is not None and view.subject.title == TITLE
    assert view.subject.ref == f"meeting:{world.project.key}/{meeting.number}"
    await _service.replace_participants(
        db_session, meeting, [ParticipantIn(user_id=world.user("author").id)], world.user("author")
    )
    await db_session.commit()
    [hidden] = await render_notifications(db_session, world.user("participant"), rows)
    assert not hidden.accessible and hidden.subject is None
    assert TITLE not in hidden.title


async def test_updates_notify_participants_and_reach_who_lost_sight(
    db_session: AsyncSession, world: World, realtime_recorder
) -> None:
    meeting = await _create(db_session, world, "project", "participant")
    realtime_recorder.flush()
    await db_session.refresh(meeting)
    await _service.update(
        db_session,
        meeting,
        MeetingUpdate(lock_version=meeting.lock_version, visibility="participants", location="Room 4"),
        world.user("author"),
    )
    await db_session.commit()
    [event] = [e for e in realtime_recorder.flush() if e.type == MessageType.MEETING_UPDATED]
    # The member saw it before the change, so they hear about it once more (to refetch and drop it).
    assert user_topic(world.user("member").id) in event.topics
    assert sorted(event.payload["changed"]) == ["location", "visibility"]
    row = await db_session.scalar(
        select(Notification).where(
            Notification.meeting_id == meeting.id, Notification.user_id == world.user("participant").id
        )
    )
    assert row is not None and row.event_count == 2
    [view] = await render_notifications(db_session, world.user("participant"), [row])
    assert {c.field for c in view.changes} == {"location", "visibility"}
