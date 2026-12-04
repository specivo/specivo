"""A replace may name the people a read showed: current participants who could not be added today.

A read names an inactive user the reader may list (with id and login) and
shows every guest with its id. A request may name such a person only when
they are already a participant of the meeting or series: naming them keeps
their row (with the role sent), leaving them out removes them. Anyone else
who is inactive or hidden is refused with the same 422 as an id nobody has,
so nothing is ever added this way.

This composes with keeping the users the actor may not list
(``test_meeting_participants_keep_hidden``): their rows stay whatever the
request says, and naming their id is still refused.

The cast: ``locked`` (L) is a participant, then is locked; ``stranger``
(S) is locked and never a participant; ``former`` (F) is a participant who
leaves the project, so ``meeting_only`` (P), whose role lists only the
members of its projects, may not list F.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.mcp.register.meetings import specivo_create_meeting, specivo_show_meeting, specivo_update_meeting
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesParticipant
from specivo.models.member import Member
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.meeting import ParticipantIn
from specivo.schemas.meeting_series import MeetingSeriesUpdate, SeriesParticipantIn
from specivo.services import meeting_participants
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import USERS_VISIBILITY_MEMBERS, clear_role_cache
from tests.factories.user import UserFactory
from tests.integration import mcp_meeting_world
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

GUEST = "Nok Sriwan"
NO_SUCH_ID = 2_000_000_000

#: Rows as stored: user id or guest name to role.
Stored = dict[object, str]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MKI")
    roles = {r.name: r for r in (await db_session.execute(select(Role).where(Role.name.like("MKI %")))).scalars()}
    roles["MKI Meeting only"].users_visibility = USERS_VISIBILITY_MEMBERS
    for name in ("locked", "stranger", "former"):
        user = UserFactory.build(login=f"mki_{name}", display_name=f"MKI {name}", status="active")
        db_session.add(user)
        await db_session.flush()
        await join(db_session, user, w.project, roles["MKI Editor"])
        w.users[name] = user
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def _lock(db: AsyncSession, w: World, *names: str) -> None:
    ids = [w.user(n).id for n in names]
    await db.execute(update(User).where(User.id.in_(ids)).values(status="locked"))
    await db.commit()
    for n in names:
        await db.refresh(w.user(n))


async def _leave(db: AsyncSession, w: World) -> None:
    await db.execute(delete(Member).where(Member.user_id == w.user("former").id))
    await db.commit()
    clear_role_cache(db)


async def _meeting(client: AsyncClient, w: World, db: AsyncSession, *, visibility: str = "project") -> int:
    """The author's meeting: L (organizer), ``participant``, P and a guest; then L is locked."""
    meeting = await create_meeting(
        client,
        w,
        "author",
        visibility=visibility,
        participants=[
            {"user_id": w.user("locked").id, "role": "organizer"},
            {"user_id": w.user("participant").id},
            {"user_id": w.user("meeting_only").id},
            {"external_name": GUEST},
        ],
    )
    await _lock(db, w, "locked", "stranger")
    return int(meeting["number"])


async def _row(db: AsyncSession, w: World, number: int) -> Meeting:
    stmt = select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == number)
    return (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one()


async def _stored(db: AsyncSession, w: World, number: int) -> Stored:
    meeting = await _row(db, w, number)
    rows = await db.execute(
        select(MeetingParticipant, ExternalParticipant)
        .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingParticipant.external_participant_id)
        .where(MeetingParticipant.meeting_id == meeting.id)
        .execution_options(populate_existing=True)
    )
    return {(row.user_id if row.user_id is not None else ext.name): row.role for row, ext in rows.all()}


async def _guest_count(db: AsyncSession, w: World) -> int:
    rows = await db.scalars(
        select(ExternalParticipant.id).where(
            ExternalParticipant.project_id == w.project.id, ExternalParticipant.name == GUEST
        )
    )
    return len(list(rows))


def _sent_back(participants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The request a client builds from what a read returned: each person by id, with its role."""
    sent = []
    for p in participants:
        if p["user"] is not None:
            assert p["user"]["id"] is not None, p
            sent.append({"user_id": p["user"]["id"], "role": p["role"]})
        else:
            sent.append({"external_participant_id": p["external"]["id"], "role": p["role"]})
    return sent


async def _put(client: AsyncClient, w: World, who: str, number: int, participants: list[dict]) -> Any:
    return await call(client, w, who, "PUT", f"{w.base}{number}/participants/", json={"participants": participants})


def _errors(resp: Any) -> list[dict]:
    assert resp.status_code == 422, resp.text
    return resp.json()["errors"]


# ---------------------------------------------------------------------------
# Meetings over REST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_rest_round_trip_of_a_read_keeps_everyone(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    before = await _stored(db_session, world, number)
    read = await call(client, world, who, "GET", f"{world.base}{number}/")
    assert read.status_code == 200, read.text

    resp = await _put(client, world, who, number, _sent_back(read.json()["participants"]))

    assert resp.status_code == 200, resp.text
    assert await _stored(db_session, world, number) == before
    assert before[world.user("locked").id] == "organizer"


@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_rest_naming_a_kept_inactive_user_may_change_the_role(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    sent = [{"user_id": world.user("locked").id, "role": "attendee"}, {"user_id": world.user("participant").id}]

    resp = await _put(client, world, who, number, sent)

    assert resp.status_code == 200, resp.text
    assert await _stored(db_session, world, number) == {
        world.user("locked").id: "attendee",
        world.user("participant").id: "attendee",
    }


@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_rest_leaving_out_an_inactive_user_removes_them(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)

    resp = await _put(client, world, who, number, [{"user_id": world.user("participant").id}])

    assert resp.status_code == 200, resp.text
    assert await _stored(db_session, world, number) == {world.user("participant").id: "attendee"}


@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_rest_adding_an_inactive_non_participant_is_refused_like_an_unknown_id(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    before = await _stored(db_session, world, number)
    keep = [{"user_id": world.user("locked").id}]

    stranger = await _put(client, world, who, number, [*keep, {"user_id": world.user("stranger").id}])
    nobody = await _put(client, world, who, number, [*keep, {"user_id": NO_SUCH_ID}])

    assert _errors(stranger) == _errors(nobody)
    assert await _stored(db_session, world, number) == before


async def test_rest_create_with_an_inactive_user_is_refused_like_an_unknown_id(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _lock(db_session, world, "locked")
    body = {"title": "Weekly planning", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok"}

    inactive = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={**body, "participants": [{"user_id": world.user("locked").id}]},
    )
    nobody = await call(
        client, world, "author", "POST", world.base, json={**body, "participants": [{"user_id": NO_SUCH_ID}]}
    )

    assert _errors(inactive) == _errors(nobody)
    assert await db_session.scalar(select(Meeting.id).where(Meeting.project_id == world.project.id)) is None


@pytest.mark.parametrize("who", ["meeting_only", "agent_for_meeting_only"])
async def test_rest_hidden_users_stay_while_inactive_listable_users_follow_the_request(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    """F (hidden from P) stays whatever is sent; L (inactive, listable) is kept when named, removed when not."""
    meeting = await create_meeting(
        client,
        world,
        "author",
        participants=[
            {"user_id": world.user("former").id, "role": "organizer"},
            {"user_id": world.user("locked").id},
            {"user_id": world.user("meeting_only").id},
        ],
    )
    number = int(meeting["number"])
    await _lock(db_session, world, "locked")
    await _leave(db_session, world)
    former, locked, me = (world.user(n).id for n in ("former", "locked", "meeting_only"))
    read = await call(client, world, who, "GET", f"{world.base}{number}/")
    # What P can send back: everyone the read names (F is "Someone", without an id).
    sent = _sent_back([p for p in read.json()["participants"] if p["user"]["id"] is not None])

    kept = await _put(
        client, world, who, number, [{**s, "role": "organizer"} if s["user_id"] == locked else s for s in sent]
    )
    assert kept.status_code == 200, kept.text
    assert await _stored(db_session, world, number) == {former: "organizer", locked: "organizer", me: "attendee"}

    # Naming F is refused like an id nobody has: P cannot list F, a known participant or not.
    hidden = await _put(client, world, who, number, [{"user_id": former}, {"user_id": me}])
    nobody = await _put(client, world, who, number, [{"user_id": NO_SUCH_ID}, {"user_id": me}])
    assert _errors(hidden) == _errors(nobody)

    dropped = await _put(client, world, who, number, [{"user_id": me}])
    assert dropped.status_code == 200, dropped.text
    assert await _stored(db_session, world, number) == {former: "organizer", me: "attendee"}


# ---------------------------------------------------------------------------
# Meetings over MCP
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("tool_engine", "use_test_session")
@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_mcp_update_keeps_an_inactive_user_it_names_and_removes_one_it_leaves_out(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    ref = f"meeting:MKI/{number}"
    shown = await mcp_meeting_world.call(world, who, specivo_show_meeting, ref=ref, include=["participants"])
    assert f"({world.user('locked').login})" in shown and f"{GUEST} (guest)" in shown
    logins = [world.user(n).login for n in ("locked", "participant", "meeting_only")]
    guests_before = await _guest_count(db_session, world)

    text = await mcp_meeting_world.call(
        world, who, specivo_update_meeting, ref=ref, participants=logins, guests=[GUEST]
    )

    assert text.startswith("Updated"), text
    # MCP names no role: everyone named is an attendee; the same guest row stays.
    assert await _stored(db_session, world, number) == {
        world.user("locked").id: "attendee",
        world.user("participant").id: "attendee",
        world.user("meeting_only").id: "attendee",
        GUEST: "attendee",
    }
    assert await _guest_count(db_session, world) == guests_before

    await mcp_meeting_world.call(world, who, specivo_update_meeting, ref=ref, participants=logins[1:])
    assert await _stored(db_session, world, number) == {
        world.user("participant").id: "attendee",
        world.user("meeting_only").id: "attendee",
    }


@pytest.mark.usefixtures("tool_engine", "use_test_session")
@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_mcp_guest_name_keeps_the_meetings_guest_over_an_older_namesake(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    """Two visible guests share a name; the meeting has the newer one. Sending its name back keeps that row."""
    older, newer = (ExternalParticipant(project_id=world.project.id, name=GUEST) for _ in range(2))
    db_session.add(older)
    await db_session.flush()
    db_session.add(newer)
    await db_session.commit()
    created = await create_meeting(
        client, world, "author", participants=[{"external_participant_id": newer.id, "role": "organizer"}]
    )
    number = int(created["number"])

    text = await mcp_meeting_world.call(
        world, who, specivo_update_meeting, ref=f"meeting:MKI/{number}", guests=[GUEST.lower()]
    )

    assert text.startswith("Updated"), text
    meeting = await _row(db_session, world, number)
    rows = await db_session.execute(
        select(MeetingParticipant.external_participant_id, MeetingParticipant.role).where(
            MeetingParticipant.meeting_id == meeting.id
        )
    )
    assert rows.all() == [(newer.id, "attendee")]
    assert await _guest_count(db_session, world) == 2


@pytest.mark.usefixtures("tool_engine", "use_test_session")
@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_mcp_adding_an_inactive_non_participant_is_refused_like_an_unknown_login(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    ref = f"meeting:MKI/{number}"
    before = await _stored(db_session, world, number)

    stranger = await mcp_meeting_world.refused_fresh(
        db_session, world, who, specivo_update_meeting, ref=ref, participants=[world.user("stranger").login]
    )
    nobody = await mcp_meeting_world.refused_fresh(
        db_session, world, who, specivo_update_meeting, ref=ref, participants=["mki_no_such_login"]
    )

    assert stranger.replace(world.user("stranger").login, "X") == nobody.replace("mki_no_such_login", "X")
    assert await _stored(db_session, world, number) == before
    created = await mcp_meeting_world.refused_fresh(
        db_session,
        world,
        who,
        specivo_create_meeting,
        project_key="MKI",
        title="Planning",
        starts_at="2026-12-04T10:00",
        participants=[world.user("locked").login],
    )
    assert created.replace(world.user("locked").login, "X") == nobody.replace("mki_no_such_login", "X")


# ---------------------------------------------------------------------------
# Guests the actor may not see (the participant rule alone)
#
# A current guest is visible to whoever may open the meeting, so the actor
# here is one who may not: the services refuse such an actor under the row
# lock (404, ``test_meeting_write_recheck``), and these tests run the rule
# (``meeting_participants.resolve`` and ``replace``) on its own.
# ---------------------------------------------------------------------------


async def _replace(db: AsyncSession, meeting: Meeting, entries: list[ParticipantIn], actor: User) -> None:
    current = await meeting_participants.keys_of_meeting(db, meeting.id)
    wanted = await meeting_participants.resolve(db, meeting.project_id, entries, actor, current)
    await meeting_participants.replace(db, meeting, wanted, actor)


async def _restricted_with_guest(client: AsyncClient, w: World, db: AsyncSession) -> tuple[Meeting, int]:
    """A restricted meeting of the author with ``participant`` and the guest, without P (P cannot see the guest)."""
    created = await create_meeting(
        client,
        w,
        "author",
        visibility="participants",
        participants=[{"user_id": w.user("participant").id}, {"external_name": GUEST, "role": "organizer"}],
    )
    meeting = await _row(db, w, int(created["number"]))
    guest_id = await db.scalar(
        select(MeetingParticipant.external_participant_id).where(
            MeetingParticipant.meeting_id == meeting.id, MeetingParticipant.external_participant_id.is_not(None)
        )
    )
    assert guest_id is not None
    return meeting, guest_id


async def _refusal(db: AsyncSession, meeting: Meeting, entry: ParticipantIn, actor: User) -> tuple[str, str | None]:
    with pytest.raises(ValidationError) as refused:
        await _replace(db, meeting, [entry], actor)
    return refused.value.message, refused.value.field


async def test_a_hidden_guest_is_kept_by_naming_it(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    meeting, guest_id = await _restricted_with_guest(client, world, db_session)
    actor = world.user("meeting_only")
    entries = [ParticipantIn(user_id=world.user("participant").id), ParticipantIn(external_participant_id=guest_id)]

    await _replace(db_session, meeting, entries, actor)

    assert await _stored(db_session, world, meeting.number) == {
        world.user("participant").id: "attendee",
        GUEST: "attendee",
    }


async def test_the_service_refuses_an_actor_who_may_not_open_the_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting, guest_id = await _restricted_with_guest(client, world, db_session)
    before = await _stored(db_session, world, meeting.number)
    entries = [ParticipantIn(user_id=world.user("participant").id), ParticipantIn(external_participant_id=guest_id)]

    with pytest.raises(NotFoundError):
        await MeetingService().replace_participants(db_session, meeting, entries, world.user("meeting_only"))

    assert await _stored(db_session, world, meeting.number) == before


async def test_a_hidden_guest_is_kept_by_its_name(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    """The MCP way: the name finds the participant guest, no namesake is created."""
    meeting, _guest_id = await _restricted_with_guest(client, world, db_session)

    await _replace(
        db_session, meeting, [ParticipantIn(external_name=GUEST.upper(), role="organizer")], world.user("meeting_only")
    )

    assert await _stored(db_session, world, meeting.number) == {GUEST: "organizer"}
    assert await _guest_count(db_session, world) == 1


async def test_a_hidden_guest_of_another_meeting_is_refused_like_an_unknown_id(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    _meeting_with_guest, guest_id = await _restricted_with_guest(client, world, db_session)
    other = await create_meeting(
        client, world, "author", visibility="participants", participants=[{"user_id": world.user("participant").id}]
    )
    meeting = await _row(db_session, world, int(other["number"]))
    actor = world.user("meeting_only")
    before = await _stored(db_session, world, meeting.number)

    hidden = await _refusal(db_session, meeting, ParticipantIn(external_participant_id=guest_id), actor)
    nobody = await _refusal(db_session, meeting, ParticipantIn(external_participant_id=NO_SUCH_ID), actor)

    assert hidden == nobody == ("Unknown external participant in the participants", "participants")
    assert await _stored(db_session, world, meeting.number) == before


async def test_a_hidden_guest_left_out_is_removed(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    meeting, _guest_id = await _restricted_with_guest(client, world, db_session)

    await _replace(
        db_session, meeting, [ParticipantIn(user_id=world.user("participant").id)], world.user("meeting_only")
    )

    assert await _stored(db_session, world, meeting.number) == {world.user("participant").id: "attendee"}


# ---------------------------------------------------------------------------
# Meeting series
# ---------------------------------------------------------------------------


def _series_base(w: World) -> str:
    return f"/api/v1/projects/{w.project.key}/meeting-series/"


async def _series_rows(db: AsyncSession, series_id: int) -> dict[object, str]:
    rows = await db.execute(
        select(MeetingSeriesParticipant, ExternalParticipant)
        .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingSeriesParticipant.external_participant_id)
        .where(MeetingSeriesParticipant.series_id == series_id)
        .execution_options(populate_existing=True)
    )
    return {(row.user_id if row.user_id is not None else ext.name): row.role for row, ext in rows.all()}


async def _series(client: AsyncClient, w: World, db: AsyncSession, *, visibility: str = "project") -> dict:
    """The author's weekly series: L (organizer), ``participant`` and the guest (by id); then L is locked."""
    guest = await call(
        client, w, "author", "POST", f"/api/v1/projects/{w.project.key}/external-participants/", json={"name": GUEST}
    )
    assert guest.status_code == 201, guest.text
    body = {
        "name": "Weekly planning",
        "dtstart": "2026-12-07T10:00:00",
        "timezone": "Asia/Bangkok",
        "duration_minutes": 30,
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        "visibility": visibility,
        "participants": [
            {"user_id": w.user("locked").id, "role": "organizer"},
            {"user_id": w.user("participant").id},
            {"external_participant_id": guest.json()["id"]},
        ],
    }
    resp = await call(client, w, "author", "POST", _series_base(w), json=body)
    assert resp.status_code == 201, resp.text
    await _lock(db, w, "locked", "stranger")
    return resp.json()


async def _patch_series(client: AsyncClient, w: World, who: str, series: dict, participants: list[dict]) -> Any:
    url = f"{_series_base(w)}{series['id']}/"
    lock = (await call(client, w, who, "GET", url)).json()["lock_version"]
    return await call(client, w, who, "PATCH", url, json={"lock_version": lock, "participants": participants})


@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_series_round_trip_keeps_everyone_and_leaving_out_removes(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    series = await _series(client, world, db_session)
    before = await _series_rows(db_session, series["id"])
    read = await call(client, world, who, "GET", f"{_series_base(world)}{series['id']}/")
    assert read.status_code == 200, read.text

    same = await _patch_series(client, world, who, series, _sent_back(read.json()["participants"]))
    assert same.status_code == 200, same.text
    assert same.json()["lock_version"] == read.json()["lock_version"]
    assert await _series_rows(db_session, series["id"]) == before

    recast = await _patch_series(client, world, who, series, [{"user_id": world.user("locked").id}])
    assert recast.status_code == 200, recast.text
    assert await _series_rows(db_session, series["id"]) == {world.user("locked").id: "attendee"}

    dropped = await _patch_series(client, world, who, series, [{"user_id": world.user("participant").id}])
    assert dropped.status_code == 200, dropped.text
    assert await _series_rows(db_session, series["id"]) == {world.user("participant").id: "attendee"}


@pytest.mark.parametrize("who", ["author", "agent_for_author"])
async def test_series_adding_an_inactive_non_participant_is_refused_like_an_unknown_id(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    series = await _series(client, world, db_session)
    before = await _series_rows(db_session, series["id"])

    stranger = await _patch_series(client, world, who, series, [{"user_id": world.user("stranger").id}])
    nobody = await _patch_series(client, world, who, series, [{"user_id": NO_SUCH_ID}])

    assert _errors(stranger) == _errors(nobody)
    assert await _series_rows(db_session, series["id"]) == before


async def test_series_hidden_guest_is_kept_by_naming_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """A restricted series P is not in: P cannot see its guest, but the rule keeps it when named.

    The service refuses P (404 under the series' lock); the rule runs on its own, as for meetings above.
    """
    created = await _series(client, world, db_session, visibility="participants")
    series = await db_session.get(MeetingSeries, created["id"], populate_existing=True)
    assert series is not None
    guest_id = next(p["external"]["id"] for p in created["participants"] if p["external"] is not None)
    actor = world.user("meeting_only")
    service = MeetingSeriesService()
    kept = [
        SeriesParticipantIn(user_id=world.user("participant").id),
        SeriesParticipantIn(external_participant_id=guest_id, role="organizer"),
    ]

    with pytest.raises(NotFoundError):
        await service.update(
            db_session,
            world.project,
            series,
            MeetingSeriesUpdate(lock_version=series.lock_version, participants=kept),
            actor,
        )

    async def replace(entries: list[SeriesParticipantIn]) -> None:
        current = await service._people_keys(db_session, series)
        wanted = await service._resolve_people(db_session, world.project.id, entries, actor, current)
        await service._replace_people(db_session, series, wanted, actor)

    await replace(kept)
    assert await _series_rows(db_session, series.id) == {world.user("participant").id: "attendee", GUEST: "organizer"}

    await replace(kept[:1])
    assert await _series_rows(db_session, series.id) == {world.user("participant").id: "attendee"}
