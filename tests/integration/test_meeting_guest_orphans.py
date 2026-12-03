"""External people of a restricted meeting go with it, so their names never surface for other readers.

A guest who appears only in restricted meetings is hidden from members who
cannot open them. Without pruning, deleting the last such meeting (or
dropping the guest from it) would leave the guest "in no meeting" and so
listed for every meetings reader of the project. Driven through REST as
non-admin users: ``member`` and ``manager`` could never open the meeting,
``deleter`` (a participant) deletes it. Every refusal is checked by the
absence of the guest's name and organisation in the body, not only by status.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import MAPPED_PERSON, Speaker, normalize_label
from specivo.models.meeting import ExternalParticipant, Meeting
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Acquisition shortlist review"
GUEST = "Orchid Counsel Wattana"
ORGANISATION = "Lotus Advisory Partners"
OUTSIDERS = ("member", "manager")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MGO")


def _directory(world: World) -> str:
    return f"/api/v1/projects/{world.project.key}/external-participants/"


async def _restricted_with_guest(
    client: AsyncClient, world: World, db_session: AsyncSession, *, title: str = SECRET, name: str = GUEST
) -> tuple[dict, int]:
    """A restricted meeting of the author with the deleter and the guest; the meeting and the guest's id."""
    meeting = await create_meeting(
        client,
        world,
        title=title,
        visibility="participants",
        participants=[{"user_id": world.user("deleter").id}, {"external_name": name}],
    )
    guest = next(p["external"] for p in meeting["participants"] if p["external"] is not None)
    row = await db_session.get(ExternalParticipant, guest["id"])
    assert row is not None
    row.organisation = ORGANISATION
    await db_session.commit()
    return meeting, int(guest["id"])


async def _assert_hidden(client: AsyncClient, world: World, who: str, guest_id: int) -> None:
    """*who* finds the guest nowhere: not listed, not searchable, not readable by id."""
    for path in (_directory(world), f"{_directory(world)}?q=orchid", f"{_directory(world)}{guest_id}/"):
        resp = await call(client, world, who, "GET", path)
        assert resp.status_code in (200, 404), (who, path, resp.text)
        assert GUEST not in resp.text and ORGANISATION not in resp.text, (who, path)
    detail = await call(client, world, who, "GET", f"{_directory(world)}{guest_id}/")
    assert detail.status_code == 404
    listed = await call(client, world, who, "GET", f"{_directory(world)}?q=orchid")
    assert listed.json()["total_count"] == 0


async def _exists(db_session: AsyncSession, guest_id: int) -> bool:
    return bool(
        await db_session.scalar(
            select(func.count()).select_from(ExternalParticipant).where(ExternalParticipant.id == guest_id)
        )
    )


async def test_deleting_the_last_restricted_meeting_deletes_its_guest(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting, guest_id = await _restricted_with_guest(client, world, db_session)
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)
    seen = await call(client, world, "deleter", "GET", f"{_directory(world)}{guest_id}/")
    assert seen.status_code == 200 and seen.json()["name"] == GUEST

    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{meeting['number']}/")
    assert resp.status_code == 204, resp.text

    for who in (*OUTSIDERS, "deleter", "author"):
        await _assert_hidden(client, world, who, guest_id)
    assert not await _exists(db_session, guest_id)


async def test_dropping_the_guest_from_a_restricted_meeting_deletes_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting, guest_id = await _restricted_with_guest(client, world, db_session)
    resp = await call(
        client,
        world,
        "author",
        "PUT",
        f"{world.base}{meeting['number']}/participants/",
        json={"participants": [{"user_id": world.user("deleter").id}]},
    )
    assert resp.status_code == 200, resp.text
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)
    assert not await _exists(db_session, guest_id)
    # The meeting itself is untouched and still restricted.
    assert (await call(client, world, "member", "GET", f"{world.base}{meeting['number']}/")).status_code == 404


async def test_a_guest_another_restricted_meeting_still_names_stays_hidden(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    first, guest_id = await _restricted_with_guest(client, world, db_session)
    await create_meeting(
        client,
        world,
        title="Second shortlist review",
        visibility="participants",
        participants=[{"external_participant_id": guest_id}],
    )
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{first['number']}/")
    assert resp.status_code == 204
    assert await _exists(db_session, guest_id)
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)
    # The author, who may open the second meeting, still finds them.
    seen = await call(client, world, "author", "GET", f"{_directory(world)}{guest_id}/")
    assert seen.status_code == 200 and seen.json()["name"] == GUEST


async def test_a_guest_mapped_as_a_speaker_elsewhere_stays_and_stays_hidden(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    first, guest_id = await _restricted_with_guest(client, world, db_session)
    other = await create_meeting(
        client,
        world,
        title="Board call",
        visibility="participants",
        participants=[{"user_id": world.user("deleter").id}],
    )
    db_session.add(
        Speaker(
            conversation_id=await db_session.scalar(select(Meeting.conversation_id).where(Meeting.id == other["id"])),
            label=GUEST,
            label_normalized=normalize_label(GUEST),
            external_participant_id=guest_id,
            mapped_by=MAPPED_PERSON,
        )
    )
    await db_session.commit()
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{first['number']}/")
    assert resp.status_code == 204
    assert await _exists(db_session, guest_id)
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)


async def test_a_guest_of_an_open_meeting_stays_in_the_directory(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Only restricted meetings prune: a guest everyone could already see is kept for reuse."""
    meeting = await create_meeting(client, world, title="Open planning", participants=[{"external_name": GUEST}])
    guest_id = int(meeting["participants"][0]["external"]["id"])
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{meeting['number']}/")
    assert resp.status_code == 204
    assert await _exists(db_session, guest_id)
    seen = await call(client, world, "member", "GET", f"{_directory(world)}{guest_id}/")
    assert seen.status_code == 200 and seen.json()["name"] == GUEST


async def test_a_guest_only_mapped_as_a_speaker_of_the_deleted_meeting_goes_with_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await create_meeting(
        client, world, title=SECRET, visibility="participants", participants=[{"user_id": world.user("deleter").id}]
    )
    created = await call(client, world, "deleter", "POST", _directory(world), json={"name": GUEST})
    assert created.status_code == 201, created.text
    guest_id = int(created.json()["id"])
    db_session.add(
        Speaker(
            conversation_id=await db_session.scalar(select(Meeting.conversation_id).where(Meeting.id == meeting["id"])),
            label=GUEST,
            label_normalized=normalize_label(GUEST),
            external_participant_id=guest_id,
            mapped_by=MAPPED_PERSON,
        )
    )
    await db_session.commit()
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{meeting['number']}/")
    assert resp.status_code == 204
    assert not await _exists(db_session, guest_id)
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)


async def test_a_directory_guest_dropped_from_a_restricted_meeting_is_deleted_too(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Made through the directory first: once only a restricted meeting named them, the same rule applies."""
    created = await call(client, world, "author", "POST", _directory(world), json={"name": GUEST})
    guest_id = int(created.json()["id"])
    meeting = await create_meeting(
        client, world, title=SECRET, visibility="participants", participants=[{"external_participant_id": guest_id}]
    )
    resp = await call(
        client, world, "author", "PUT", f"{world.base}{meeting['number']}/participants/", json={"participants": []}
    )
    assert resp.status_code == 200, resp.text
    assert not await _exists(db_session, guest_id)
    for who in OUTSIDERS:
        await _assert_hidden(client, world, who, guest_id)


async def test_the_same_name_after_a_prune_is_a_new_person(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting, guest_id = await _restricted_with_guest(client, world, db_session)
    assert (await call(client, world, "deleter", "DELETE", f"{world.base}{meeting['number']}/")).status_code == 204
    again = await create_meeting(
        client, world, who="deleter", title="Open sync", participants=[{"external_name": GUEST}]
    )
    external = again["participants"][0]["external"]
    assert external["id"] != guest_id
    assert external["organisation"] is None and ORGANISATION not in str(again)
