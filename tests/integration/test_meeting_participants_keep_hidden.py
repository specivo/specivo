"""Replacing a meeting's participants keeps the users the actor may not name.

A read shows a user the reader (or an agent's person) may not list as
"Someone" without an id (``meeting_participants.people_out``), and a request
naming that user's id is refused. So a replace built from a read cannot name
them, and leaving them out does not remove them: their rows stay as they are.
Whoever may list them (an administrator, a role that lists everyone) still
removes them by leaving them out. Guests and visible users behave as before.

The cast: ``former`` (F) is a participant of a meeting and of a series, then
leaves the project. ``meeting_only`` (P) manages meetings with a role that
lists only members of the projects it reaches, so P may not list F; the
agent working for P holds a role that lists everyone, so the account alone
could. ``author`` and ``admin`` may list F.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.meetings import specivo_update_meeting
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.meeting_series import MeetingSeriesParticipant
from specivo.models.member import Member
from specivo.models.role import Role
from specivo.services import meeting_participants
from specivo.services.permission_service import USERS_VISIBILITY_MEMBERS, clear_role_cache
from tests.factories.user import UserFactory
from tests.integration import mcp_meeting_world
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

FORMER_NAME = "Pim Hidden Chaiwat"
FORMER_LOGIN = "mkh_former"
GUEST = "Nok Sriwan"
SOMEONE = {"id": None, "login": None, "name": "Someone"}

#: Rows as stored: user id or guest name to (role, created_by_id).
Stored = dict[object, tuple[str, int | None]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MKH")
    roles = {r.name: r for r in (await db_session.execute(select(Role).where(Role.name.like("MKH %")))).scalars()}
    # P lists only members of the projects it reaches; the agent's Editor role lists everyone.
    roles["MKH Meeting only"].users_visibility = USERS_VISIBILITY_MEMBERS
    former = UserFactory.build(login=FORMER_LOGIN, display_name=FORMER_NAME, status="active")
    db_session.add(former)
    await db_session.flush()
    await join(db_session, former, w.project, roles["MKH Editor"])
    w.users["former"] = former
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def _leave(db: AsyncSession, w: World) -> None:
    await db.execute(delete(Member).where(Member.user_id == w.user("former").id))
    await db.commit()
    clear_role_cache(db)


async def _meeting(client: AsyncClient, w: World, db: AsyncSession) -> int:
    """The author's meeting: F (organizer), P, ``participant`` and a guest; then F leaves the project."""
    meeting = await create_meeting(
        client,
        w,
        "author",
        participants=[
            {"user_id": w.user("former").id, "role": "organizer"},
            {"user_id": w.user("meeting_only").id},
            {"user_id": w.user("participant").id},
            {"external_name": GUEST},
        ],
    )
    await _leave(db, w)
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
    return {
        (row.user_id if row.user_id is not None else external.name): (row.role, row.created_by_id)
        for row, external in rows.all()
    }


def _named(text: str) -> bool:
    return FORMER_NAME in text or FORMER_LOGIN in text


def _visible_list(w: World) -> list[dict]:
    """What P can send back: the visible users, with ``participant`` now an organizer; no guest."""
    return [{"user_id": w.user("meeting_only").id}, {"user_id": w.user("participant").id, "role": "organizer"}]


async def _replace(client: AsyncClient, w: World, who: str, number: int, participants: list[dict]) -> dict:
    resp = await call(client, w, who, "PUT", f"{w.base}{number}/participants/", json={"participants": participants})
    assert resp.status_code == 200, (who, resp.text)
    return resp.json()


def _assert_kept(w: World, before: Stored, after: Stored) -> None:
    """F's row as it was; the visible users replaced as asked; the guest left out is gone."""
    former_id = w.user("former").id
    assert after[former_id] == before[former_id] == ("organizer", w.user("author").id)
    assert after[w.user("participant").id][0] == "organizer"
    assert after[w.user("meeting_only").id][0] == "attendee"
    assert GUEST not in after
    assert set(after) == {former_id, w.user("participant").id, w.user("meeting_only").id}


@pytest.mark.parametrize("who", ["agent_for_meeting_only", "meeting_only"])
async def test_rest_replace_keeps_a_user_the_actor_may_not_list(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    before = await _stored(db_session, world, number)

    body = await _replace(client, world, who, number, _visible_list(world))

    _assert_kept(world, before, await _stored(db_session, world, number))
    # The answer shows F as a read does: "Someone", never the id, login or name.
    users = [p["user"] for p in body["participants"] if p["user"] is not None]
    assert users.count(SOMEONE) == 1, body
    assert world.user("former").id not in {u["id"] for u in users}
    assert not _named(str(body)), body


@pytest.mark.parametrize("who", ["agent_for_meeting_only", "meeting_only"])
async def test_rest_replace_that_only_leaves_out_hidden_users_changes_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)
    # Everyone the agent's person can name, as they are: only F is left out.
    sent = [{"user_id": world.user(n).id} for n in ("meeting_only", "participant")]
    before = await _stored(db_session, world, number)
    version = (await _row(db_session, world, number)).lock_version

    await _replace(client, world, who, number, [*sent, {"external_name": GUEST}])

    assert await _stored(db_session, world, number) == before
    assert (await _row(db_session, world, number)).lock_version == version


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_mcp_update_meeting_keeps_a_user_the_agents_person_may_not_list(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, db_session)
    before = await _stored(db_session, world, number)

    text = await mcp_meeting_world.call(
        world,
        "agent_for_meeting_only",
        specivo_update_meeting,
        ref=f"meeting:MKH/{number}",
        participants=[world.user("meeting_only").login, world.user("participant").login],
    )

    assert text.startswith("Updated"), text
    assert not _named(text), text
    after = await _stored(db_session, world, number)
    former_id = world.user("former").id
    assert after[former_id] == before[former_id]
    assert set(after) == {former_id, world.user("meeting_only").id, world.user("participant").id}


@pytest.mark.parametrize("who", ["admin", "author"])
async def test_someone_who_may_list_the_user_still_removes_them(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    number = await _meeting(client, world, db_session)

    await _replace(client, world, who, number, _visible_list(world))

    after = await _stored(db_session, world, number)
    assert set(after) == {world.user("meeting_only").id, world.user("participant").id}


async def test_a_kept_user_is_neither_added_nor_removed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Keeping F's row is not an add (no "added you" notification) and not a remove."""
    number = await _meeting(client, world, db_session)
    meeting = await _row(db_session, world, number)
    before = await _stored(db_session, world, number)
    guest_id = await db_session.scalar(
        select(MeetingParticipant.external_participant_id).where(
            MeetingParticipant.meeting_id == meeting.id, MeetingParticipant.external_participant_id.is_not(None)
        )
    )
    wanted = [
        meeting_participants.Wanted(("user", world.user("meeting_only").id), "attendee"),
        meeting_participants.Wanted(("user", world.user("author").id), "attendee"),
    ]

    result = await meeting_participants.replace(db_session, meeting, wanted, world.user("meeting_only"))

    assert result.added_user_ids == (world.user("author").id,)
    assert result.removed_user_ids == (world.user("participant").id,)
    assert result.removed_external_ids == (guest_id,)
    former_id = world.user("former").id
    assert (await _stored(db_session, world, number))[former_id] == before[former_id]


async def _series_rows(db: AsyncSession, series_id: int) -> dict[int | None, str]:
    rows = await db.execute(
        select(MeetingSeriesParticipant.user_id, MeetingSeriesParticipant.role).where(
            MeetingSeriesParticipant.series_id == series_id
        )
    )
    return {uid: role for uid, role in rows.all()}


@pytest.mark.parametrize("who", ["agent_for_meeting_only", "meeting_only"])
async def test_series_replace_keeps_a_user_the_actor_may_not_list(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
) -> None:
    base = f"/api/v1/projects/{world.project.key}/meeting-series/"
    body = {
        "name": "Weekly planning",
        "dtstart": "2026-12-07T10:00:00",
        "timezone": "Asia/Bangkok",
        "duration_minutes": 30,
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        "participants": [
            {"user_id": world.user("former").id, "role": "organizer"},
            *({"user_id": world.user(n).id} for n in ("meeting_only", "participant")),
        ],
    }
    resp = await call(client, world, "author", "POST", base, json=body)
    assert resp.status_code == 201, resp.text
    series = resp.json()
    await _leave(db_session, world)

    url = f"{base}{series['id']}/"
    former_id = world.user("former").id

    # Leaving out only F changes nothing: the series' lock_version stays.
    same = [{"user_id": world.user(n).id} for n in ("meeting_only", "participant")]
    resp = await call(
        client, world, who, "PATCH", url, json={"lock_version": series["lock_version"], "participants": same}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["lock_version"] == series["lock_version"]

    resp = await call(
        client,
        world,
        who,
        "PATCH",
        url,
        json={"lock_version": series["lock_version"], "participants": [{"user_id": world.user("meeting_only").id}]},
    )

    assert resp.status_code == 200, resp.text
    assert not _named(resp.text), resp.text
    assert await _series_rows(db_session, series["id"]) == {
        former_id: "organizer",
        world.user("meeting_only").id: "attendee",
    }
