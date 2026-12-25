"""Meeting reads by an agent name a user only when the person it acts for may list them too.

A user a reader may not list shows as "Someone" without an id or login
(``meeting_participants.people_out``). For an agent acting for a person the
reader is both: the account and the person (``meeting_visibility``, rule 5).

The cast: ``former`` (F) created a project meeting, is its participant, is
mapped as the speaker "Alex Kim" and mapped that label, then left the
project. ``member`` (P) holds a role that lists only members of the projects
it reaches, so P may not list F; the agent working for P holds a role that
lists everyone, so the account alone could. An autonomous service account
with the same role, and an agent working for a person who may list F,
see F's name.

Every read is checked through REST and through the MCP meetings tools: the
meeting's author and participants, the speakers list (user and mapping
actor), passage ``speaker_name`` and the participant filter of the list.
The stored rows stay as they were: hiding a name changes no data.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Speaker
from specivo.mcp.register.meetings import specivo_meeting_speakers, specivo_read_transcript, specivo_show_meeting
from specivo.models.meeting import Meeting, MeetingParticipant
from specivo.models.member import Member
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import USERS_VISIBILITY_MEMBERS, clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration import mcp_meeting_world
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

FORMER_NAME = "Pim Former Chaiwat"
FORMER_LOGIN = "man_former"
VTT = (
    b"WEBVTT\n\n"
    b"00:00:01.000 --> 00:00:04.000\n<v Alex Kim>The rollout starts on Monday.</v>\n\n"
    b"00:00:04.500 --> 00:00:06.000\n<v Nok Sriwan>Agreed.</v>\n"
)

#: Readers that may not name F: the agent for P, and P's own key.
UNNAMED = ("agent", "member")
#: Readers that may: the account role alone (autonomous) and an agent whose person lists everyone.
NAMED = ("autonomous", "agent_for_deleter")


async def _account(db: AsyncSession, w: World, name: str, role: Role) -> None:
    account = ServiceAccountFactory.build(login=f"man_{name}", display_name=f"MAN {name}", status="active")
    db.add(account)
    await db.flush()
    await join(db, account, w.project, role)
    _key, raw = await ApiKeyService().create_key(db, account.id, f"man-{name}", check_scope_access=False)
    w.users[name] = account
    w.keys[name] = raw


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MAN")
    roles = {r.name: r for r in (await db_session.execute(select(Role).where(Role.name.like("MAN %")))).scalars()}
    # P (member) lists only members of the projects it reaches; the agent's Editor role lists everyone.
    roles["MAN Viewer"].users_visibility = USERS_VISIBILITY_MEMBERS
    former = UserFactory.build(login=FORMER_LOGIN, display_name=FORMER_NAME, status="active")
    db_session.add(former)
    await db_session.flush()
    await join(db_session, former, w.project, roles["MAN Editor"])
    _key, raw = await ApiKeyService().create_key(db_session, former.id, "man-former", check_scope_access=False)
    w.users["former"] = former
    w.keys["former"] = raw
    await _account(db_session, w, "autonomous", roles["MAN Editor"])
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def _meeting(client: AsyncClient, w: World, db: AsyncSession) -> int:
    """F's meeting: F a participant and the mapped speaker "Alex Kim"; then F leaves the project."""
    # Every reader takes part, so each gets the "added to a meeting" notification with F as its actor.
    meeting = await create_meeting(
        client, w, "former", participants=[{"user_id": w.user(n).id} for n in ("former", *UNNAMED, *NAMED)]
    )
    number = int(meeting["number"])
    url = f"{w.base}{number}/"
    resp = await call(client, w, "former", "POST", f"{url}transcript/", files={"file": ("call.vtt", VTT, "text/vtt")})
    assert resp.status_code == 201, resp.text
    speakers = (await call(client, w, "former", "GET", f"{url}speakers/")).json()["items"]
    alex = next(s for s in speakers if s["label"] == "Alex Kim")
    resp = await call(
        client, w, "former", "PATCH", f"{url}speakers/{alex['id']}/", json={"user_id": w.user("former").id}
    )
    assert resp.status_code == 200, resp.text
    # Exercise the stored form from older releases after the actor's name is hidden.
    await db.execute(
        update(Speaker)
        .where(Speaker.id == alex["id"])
        .values(mapped_by="agent", mapped_on_behalf_of_id=w.user("former").id)
    )
    await db.execute(delete(Member).where(Member.user_id == w.user("former").id))
    await db.commit()
    clear_role_cache(db)
    return number


async def _stored(
    db: AsyncSession, w: World, number: int
) -> tuple[int | None, set[int | None], dict[str, tuple[int | None, int | None]]]:
    """The meeting's author, its user participants and each speaker label's mapped user and mapping actor."""
    meeting = (
        await db.execute(select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == number))
    ).scalar_one()
    users = set(
        (await db.execute(select(MeetingParticipant.user_id).where(MeetingParticipant.meeting_id == meeting.id)))
        .scalars()
        .all()
    )
    rows = await db.execute(
        select(Speaker.label, Speaker.user_id, Speaker.mapped_by_id).where(
            Speaker.conversation_id == meeting.conversation_id
        )
    )
    return meeting.author_id, users, {label: (uid, by) for label, uid, by in rows.all()}


def _named(text: str) -> bool:
    return FORMER_NAME in text or FORMER_LOGIN in text


async def test_rest_reads_name_a_user_only_when_the_agents_person_may_list_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, db_session)
    url = f"{world.base}{number}/"
    former_id = world.user("former").id
    before = await _stored(db_session, world, number)

    for who in UNNAMED:
        detail = await call(client, world, who, "GET", url)
        assert detail.status_code == 200, (who, detail.text)
        body = detail.json()
        assert body["author"] == {"id": None, "login": None, "name": "Someone"}, who
        users = [p["user"] for p in body["participants"] if p["user"] is not None]
        assert {"id": None, "login": None, "name": "Someone"} in users, who
        speakers = (await call(client, world, who, "GET", f"{url}speakers/")).json()["items"]
        alex = next(s for s in speakers if s["label"] == "Alex Kim")
        assert alex["user"] == {"id": None, "login": None, "name": "Someone"}, who
        assert alex["mapped_by_user"] == {"id": None, "login": None, "name": "Someone"}, who
        assert alex["mapped_by"] == "person" and alex["own_key"] is True, who
        assert alex["on_behalf_of"] is None, who
        assert alex["name"] == "Alex Kim", who
        passages = await call(client, world, who, "GET", f"{url}passages/")
        assert passages.status_code == 200, passages.text
        assert "Alex Kim" in {p["speaker_name"] for p in passages.json()["items"]}, who
        filtered = await call(client, world, who, "GET", world.base, params={"participant": former_id})
        assert filtered.json()["total_count"] == 0, (who, filtered.text)
        for resp in (detail, passages, filtered):
            assert not _named(resp.text), (who, resp.text)
        assert not _named(str(speakers)), who

    for who in NAMED:
        detail = (await call(client, world, who, "GET", url)).json()
        assert detail["author"] == {"id": former_id, "login": FORMER_LOGIN, "name": FORMER_NAME}, who
        speakers = (await call(client, world, who, "GET", f"{url}speakers/")).json()["items"]
        alex = next(s for s in speakers if s["label"] == "Alex Kim")
        assert alex["user"]["id"] == former_id and alex["name"] == FORMER_NAME, who
        assert alex["mapped_by_user"]["login"] == FORMER_LOGIN, who
        passages = (await call(client, world, who, "GET", f"{url}passages/")).json()["items"]
        assert FORMER_NAME in {p["speaker_name"] for p in passages}, who
        filtered = await call(client, world, who, "GET", world.base, params={"participant": former_id})
        assert filtered.json()["total_count"] == 1, (who, filtered.text)

    # Hiding a name is a read-side rule: the rows still name F.
    after = await _stored(db_session, world, number)
    assert after == before
    assert after[0] == former_id and former_id in after[1] and after[2]["Alex Kim"] == (former_id, former_id)


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_mcp_meeting_tools_name_a_user_only_when_the_agents_person_may_list_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, db_session)
    ref = f"meeting:MAN/{number}"
    before = await _stored(db_session, world, number)

    def reads() -> list[tuple[object, dict]]:
        return [
            (specivo_show_meeting, {"ref": ref, "include": ["participants", "speakers"]}),
            (specivo_read_transcript, {"ref": ref}),
            (specivo_meeting_speakers, {"ref": ref}),
        ]

    for who in UNNAMED:
        for tool, kwargs in reads():
            text = await mcp_meeting_world.call(world, who, tool, **kwargs)  # type: ignore[arg-type]
            if tool is not specivo_read_transcript:
                assert "Someone" in text, (who, tool, text)
            if tool is not specivo_read_transcript:
                assert "mapped by Someone" in text and "for Someone" not in text, (who, tool, text)
            assert not _named(text), (who, tool, text)
        transcript = await mcp_meeting_world.call(world, who, specivo_read_transcript, ref=ref)
        assert "Alex Kim] The rollout" in transcript, transcript

    for who in NAMED:
        for tool, kwargs in reads():
            text = await mcp_meeting_world.call(world, who, tool, **kwargs)  # type: ignore[arg-type]
            assert FORMER_NAME in text, (who, tool, text)

    assert await _stored(db_session, world, number) == before


async def test_meeting_notifications_name_the_actor_only_when_the_agents_person_may_list_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _meeting(client, world, db_session)

    async def meeting_rows(who: str) -> list[dict]:
        resp = await call(client, world, who, "GET", "/api/v1/notifications/", params={"state": "all"})
        assert resp.status_code == 200, resp.text
        rows = [item for item in resp.json()["items"] if item["kind"] == "meeting"]
        assert rows, (who, resp.text)  # the row is there; only the actor's name is withheld
        return rows

    for who in UNNAMED:
        rows = await meeting_rows(who)
        assert not _named(str(rows)), (who, rows)
        assert "Someone" in str(rows), (who, rows)
    for who in NAMED:
        assert FORMER_NAME in str(await meeting_rows(who)), who
