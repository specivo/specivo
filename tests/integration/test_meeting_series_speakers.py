"""The series' speaker memory over REST: a label mapped by hand is mapped as ``series`` at the next import.

The memory comes before matching by name (a label that names one member is
still mapped to the remembered person), "nobody" forgets it, it never
reaches a meeting of another series or one outside any series, and it never
names someone the importer may not pick (a remembered user who is no longer
active is skipped and matching goes on).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import ExternalParticipant
from specivo.models.meeting_series import MeetingSeriesSpeaker
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

WEEKS = ("2026-11-30T03:00:00Z", "2026-12-07T03:00:00Z", "2026-12-14T03:00:00Z")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSS")


def _vtt(*cues: tuple[str, str]) -> bytes:
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i:02d}.000 --> 00:00:{i:02d}.900\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(cues)
    )
    return body.encode()


async def _series(client: AsyncClient, world: World) -> int:
    body = {
        "name": "Weekly planning",
        "dtstart": "2026-11-30T10:00:00",
        "timezone": "Asia/Bangkok",
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
    }
    resp = await call(
        client, world, "author", "POST", f"/api/v1/projects/{world.project.key}/meeting-series/", json=body
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _occurrence(client: AsyncClient, world: World, series_id: int, at: str) -> int:
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/occurrences/"
    resp = await call(client, world, "author", "POST", url, json={"occurrence_at": at})
    assert resp.status_code == 201, resp.text
    return int(resp.json()["number"])


async def _import(client: AsyncClient, world: World, number: int, *labels: str) -> dict[str, dict]:
    content = _vtt(*((label, f"Line {i}") for i, label in enumerate(labels)))
    files = {"file": ("call.vtt", content, "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    listed = await call(client, world, "author", "GET", f"{world.base}{number}/speakers/")
    return {s["label"]: s for s in listed.json()["items"]}


async def _map(client: AsyncClient, world: World, number: int, speaker_id: int, **body: object) -> None:
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/speakers/{speaker_id}/", json=body)
    assert resp.status_code == 200, resp.text


def _who(speaker: dict) -> tuple[str | None, str | None]:
    user = speaker["user"]
    return (user["login"] if user else None), speaker["mapped_by"]


async def test_a_hand_mapping_is_remembered_for_the_next_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series_id = await _series(client, world)
    first = await _occurrence(client, world, series_id, WEEKS[0])
    speakers = await _import(client, world, first, "Team lead")
    assert _who(speakers["Team lead"]) == (None, None)
    await _map(client, world, first, speakers["Team lead"]["id"], user_id=world.user("participant").id)
    remembered = await db_session.scalar(
        select(MeetingSeriesSpeaker).where(MeetingSeriesSpeaker.series_id == series_id)
    )
    assert remembered is not None and remembered.label_normalized == "team lead"
    assert remembered.user_id == world.user("participant").id and remembered.origin == "agent"

    second = await _occurrence(client, world, series_id, WEEKS[1])
    speakers = await _import(client, world, second, "TEAM  Lead")
    assert _who(speakers["TEAM Lead"]) == (world.user("participant").login, "series")

    # Mapped to nobody: forgotten, so the third meeting leaves the label unmapped.
    await _map(client, world, second, speakers["TEAM Lead"]["id"])
    third = await _occurrence(client, world, series_id, WEEKS[2])
    speakers = await _import(client, world, third, "Team lead")
    assert _who(speakers["Team lead"]) == (None, None)


async def test_the_memory_comes_before_matching_by_name(client: AsyncClient, world: World) -> None:
    label = world.user("member").display_name  # matching by name would pick ``member``
    series_id = await _series(client, world)
    first = await _occurrence(client, world, series_id, WEEKS[0])
    speakers = await _import(client, world, first, label)
    assert _who(speakers[label]) == (world.user("member").login, "auto")
    await _map(client, world, first, speakers[label]["id"], user_id=world.user("manager").id)

    second = await _occurrence(client, world, series_id, WEEKS[1])
    speakers = await _import(client, world, second, label)
    assert _who(speakers[label]) == (world.user("manager").login, "series")


async def test_an_external_participant_is_remembered(client: AsyncClient, world: World) -> None:
    series_id = await _series(client, world)
    first = await _occurrence(client, world, series_id, WEEKS[0])
    speakers = await _import(client, world, first, "Guest speaker")
    await _map(client, world, first, speakers["Guest speaker"]["id"], external_name="Somchai Prasert")
    second = await _occurrence(client, world, series_id, WEEKS[1])
    speakers = await _import(client, world, second, "Guest speaker")
    assert speakers["Guest speaker"]["mapped_by"] == "series"
    assert speakers["Guest speaker"]["external"]["name"] == "Somchai Prasert"


async def test_the_memory_stays_in_its_series(client: AsyncClient, world: World) -> None:
    series_id = await _series(client, world)
    other_id = await _series(client, world)
    first = await _occurrence(client, world, series_id, WEEKS[0])
    speakers = await _import(client, world, first, "Team lead")
    await _map(client, world, first, speakers["Team lead"]["id"], user_id=world.user("participant").id)

    other = await _occurrence(client, world, other_id, WEEKS[1])
    assert _who((await _import(client, world, other, "Team lead"))["Team lead"]) == (None, None)
    alone = int((await create_meeting(client, world))["number"])
    assert _who((await _import(client, world, alone, "Team lead"))["Team lead"]) == (None, None)


async def test_a_remembered_user_who_left_is_not_mapped(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series_id = await _series(client, world)
    first = await _occurrence(client, world, series_id, WEEKS[0])
    speakers = await _import(client, world, first, "Team lead")
    await _map(client, world, first, speakers["Team lead"]["id"], user_id=world.user("issues_only").id)
    world.user("issues_only").status = "locked"
    await db_session.commit()
    second = await _occurrence(client, world, series_id, WEEKS[1])
    assert _who((await _import(client, world, second, "Team lead"))["Team lead"]) == (None, None)


async def test_a_mapper_who_cannot_open_the_series_writes_no_memory(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    body = {
        "name": "Board",
        "dtstart": "2026-11-30T10:00:00",
        "timezone": "Asia/Bangkok",
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        "visibility": "participants",
        "participants": [{"user_id": world.user("participant").id}],
    }
    resp = await call(
        client, world, "author", "POST", f"/api/v1/projects/{world.project.key}/meeting-series/", json=body
    )
    series_id = int(resp.json()["id"])
    meeting = await call(
        client,
        world,
        "author",
        "POST",
        f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/occurrences/",
        json={"occurrence_at": WEEKS[0]},
    )
    number, lock = meeting.json()["number"], meeting.json()["lock_version"]
    opened = await call(
        client, world, "author", "PATCH", f"{world.base}{number}/", json={"lock_version": lock, "visibility": "project"}
    )
    assert opened.status_code == 200
    speakers = await _import(client, world, number, "Team lead")
    resp = await call(
        client,
        world,
        "deleter",
        "PATCH",
        f"{world.base}{number}/speakers/{speakers['Team lead']['id']}/",
        json={"user_id": world.user("member").id},
    )
    assert resp.status_code == 200, resp.text
    remembered = await db_session.scalar(
        select(MeetingSeriesSpeaker).where(MeetingSeriesSpeaker.series_id == series_id)
    )
    assert remembered is None


async def _restricted_meeting_of_open_series(client: AsyncClient, world: World) -> tuple[int, int]:
    """A series every member opens and its first meeting, restricted to ``participant``: (series id, number)."""
    series_id = await _series(client, world)
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/occurrences/"
    meeting = (await call(client, world, "author", "POST", url, json={"occurrence_at": WEEKS[0]})).json()
    number = meeting["number"]
    resp = await call(
        client,
        world,
        "author",
        "PUT",
        f"{world.base}{number}/participants/",
        json={"participants": [{"user_id": world.user("participant").id}]},
    )
    assert resp.status_code == 200, resp.text
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/",
        json={"lock_version": resp.json()["lock_version"], "visibility": "participants"},
    )
    assert resp.status_code == 200, resp.text
    return series_id, int(number)


async def test_a_guest_remembered_from_a_restricted_meeting_stays_hidden(client: AsyncClient, world: World) -> None:
    """The memory of a series every member opens does not show a guest mapped in one of its restricted meetings."""
    series_id, number = await _restricted_meeting_of_open_series(client, world)
    speakers = await _import(client, world, number, "Guest speaker")
    await _map(client, world, number, speakers["Guest speaker"]["id"], external_name="Niran Chaiyaporn")

    directory = f"/api/v1/projects/{world.project.key}/external-participants/"
    assert (await call(client, world, "member", "GET", f"{_series_url(world, series_id)}")).status_code == 200
    hidden = await call(client, world, "member", "GET", directory)
    assert hidden.status_code == 200 and "Niran Chaiyaporn" not in hidden.text
    seen = await call(client, world, "participant", "GET", directory)
    assert "Niran Chaiyaporn" in seen.text


def _series_url(world: World, series_id: int) -> str:
    return f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/"


async def test_a_guest_mapped_away_in_a_restricted_meeting_is_pruned_not_shown(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Mapped away from the guest only that restricted meeting and the series' memory named: the guest goes.

    The meeting's prune runs after the memory forgot the guest, so the guest
    is not left "in no meeting" for every member of the project to see.
    """
    _series_id, number = await _restricted_meeting_of_open_series(client, world)
    speakers = await _import(client, world, number, "Guest speaker")
    await _map(client, world, number, speakers["Guest speaker"]["id"], external_name="Niran Chaiyaporn")
    await _map(client, world, number, speakers["Guest speaker"]["id"])

    hidden = await call(client, world, "member", "GET", f"/api/v1/projects/{world.project.key}/external-participants/")
    assert hidden.status_code == 200 and "Niran Chaiyaporn" not in hidden.text
    gone = await db_session.scalar(
        select(ExternalParticipant).where(
            ExternalParticipant.project_id == world.project.id, ExternalParticipant.name == "Niran Chaiyaporn"
        )
    )
    assert gone is None
