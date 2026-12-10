"""Meeting series over REST: create, read, change and delete; occurrences; materialising; who may do what.

Every call goes through a non-admin API key unless the test is about
administrators. Times are checked in ``Asia/Bangkok`` (no daylight saving)
and ``Europe/Berlin`` (a change in March): an occurrence keeps its local
time, so its UTC instant moves. A restricted series is 404, with its
occurrences and agenda, for every member who is not one of its participants
(a project manager included), and an agent acting for a person who may not
open it gets 404 too, audited on a write.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeriesParticipant, MeetingSeriesTopic
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.meeting_world import World, add_issue, build_world, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET_NAME = "Board pricing review"
MONDAY = "2026-12-07T03:00:00Z"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSA")


def _base(world: World) -> str:
    return f"/api/v1/projects/{world.project.key}/meeting-series/"


def _weekly(**fields: object) -> dict:
    return {
        "name": "Weekly planning",
        "dtstart": "2026-12-07T10:00:00",
        "timezone": "Asia/Bangkok",
        "duration_minutes": 30,
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        **fields,
    }


async def _create(client: AsyncClient, world: World, who: str = "author", **fields: object) -> dict:
    resp = await call(client, world, who, "POST", _base(world), json=_weekly(**fields))
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _occurrences(
    client: AsyncClient, world: World, series_id: int, start: str, end: str, who: str = "author"
) -> Response:
    return await call(
        client, world, who, "GET", f"{_base(world)}{series_id}/occurrences/", params={"from": start, "to": end}
    )


async def _materialise(
    client: AsyncClient, world: World, series_id: int, at: str, who: str = "author", **body: object
) -> Response:
    return await call(
        client, world, who, "POST", f"{_base(world)}{series_id}/occurrences/", json={"occurrence_at": at, **body}
    )


def _users(world: World, *names: str) -> list[dict]:
    return [{"user_id": world.user(name).id} for name in names]


# ---------------------------------------------------------------------------
# Time zones (criterion 1)
# ---------------------------------------------------------------------------


async def test_weekly_monday_in_bangkok_lists_three_utc(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    assert series["dtstart"] == "2026-12-07T03:00:00Z"
    assert series["timezone"] == "Asia/Bangkok"
    assert series["recurrence"] == {
        "freq": "weekly",
        "interval": 1,
        "byday": ["MO"],
        "bymonthday": None,
        "bymonth": None,
        "bysetpos": None,
        "count": None,
        "until": None,
    }
    resp = await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2026-12-31T23:59:00Z")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["from"] == "2026-12-01T00:00:00Z"
    assert [o["starts_at"] for o in body["items"]] == [f"2026-12-{d:02d}T03:00:00Z" for d in (7, 14, 21, 28)]
    assert all(o["ends_at"].endswith("T03:30:00Z") and not o["materialised"] for o in body["items"])


async def test_berlin_series_keeps_its_local_time_across_daylight_saving(client: AsyncClient, world: World) -> None:
    series = await _create(client, world, dtstart="2027-03-01T10:00:00", timezone="Europe/Berlin")
    resp = await _occurrences(client, world, series["id"], "2027-03-01T00:00:00Z", "2027-04-06T00:00:00Z")
    starts = [o["starts_at"] for o in resp.json()["items"]]
    assert starts == [
        "2027-03-01T09:00:00Z",
        "2027-03-08T09:00:00Z",
        "2027-03-15T09:00:00Z",
        "2027-03-22T09:00:00Z",
        "2027-03-29T08:00:00Z",
        "2027-04-05T08:00:00Z",
    ]


# ---------------------------------------------------------------------------
# Materialising (criteria 2 and 3)
# ---------------------------------------------------------------------------


async def test_materialising_twice_returns_the_same_meeting_with_the_series_defaults(
    client: AsyncClient, world: World
) -> None:
    series = await _create(
        client,
        world,
        title="Planning",
        location="Room 4",
        visibility="participants",
        participants=[*_users(world, "participant"), {"user_id": world.user("deleter").id, "role": "organizer"}],
    )
    first = await _materialise(client, world, series["id"], MONDAY)
    assert first.status_code == 201, first.text
    again = await _materialise(client, world, series["id"], "2026-12-07T10:00:00+07:00")
    assert again.status_code == 200, again.text
    meeting = first.json()
    assert again.json()["number"] == meeting["number"]
    assert meeting["series_id"] == series["id"]
    assert meeting["occurrence_at"] == MONDAY
    assert (meeting["title"], meeting["location"], meeting["visibility"]) == ("Planning", "Room 4", "participants")
    assert (meeting["starts_at"], meeting["ends_at"], meeting["timezone"]) == (
        MONDAY,
        "2026-12-07T03:30:00Z",
        "Asia/Bangkok",
    )
    roles = {p["user"]["login"]: p["role"] for p in meeting["participants"]}
    assert roles == {world.user("participant").login: "attendee", world.user("deleter").login: "organizer"}

    listed = (await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2026-12-20T00:00:00Z")).json()
    assert [(o["starts_at"], o["materialised"], o["meeting_number"]) for o in listed["items"]] == [
        (MONDAY, True, meeting["number"]),
        ("2026-12-14T03:00:00Z", False, None),
    ]
    filtered = await call(client, world, "author", "GET", world.base, params={"series_id": series["id"]})
    assert [m["number"] for m in filtered.json()["items"]] == [meeting["number"]]


async def test_changing_the_rule_moves_only_virtual_occurrences(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    meeting = (await _materialise(client, world, series["id"], MONDAY)).json()
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_base(world)}{series['id']}/",
        json={"lock_version": series["lock_version"], "recurrence": {"freq": "weekly", "byday": ["TU"]}},
    )
    assert resp.status_code == 200, resp.text
    listed = (await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2026-12-31T23:59:00Z")).json()
    assert [(o["starts_at"], o["materialised"]) for o in listed["items"]] == [
        (MONDAY, True),
        *[(f"2026-12-{d:02d}T03:00:00Z", False) for d in (8, 15, 22, 29)],
    ]
    kept = await call(client, world, "author", "GET", f"{world.base}{meeting['number']}/")
    assert kept.json()["starts_at"] == MONDAY


async def test_a_moved_meeting_is_listed_at_its_own_time_once(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    meeting = (await _materialise(client, world, series["id"], MONDAY)).json()
    moved = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{meeting['number']}/",
        json={"lock_version": meeting["lock_version"], "starts_at": "2026-12-08T14:00:00", "ends_at": None},
    )
    assert moved.status_code == 200, moved.text
    listed = (await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2026-12-10T00:00:00Z")).json()
    assert [(o["occurrence_at"], o["starts_at"], o["materialised"]) for o in listed["items"]] == [
        (MONDAY, "2026-12-08T07:00:00Z", True)
    ]


async def test_cancelling_an_occurrence(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    created = await _materialise(client, world, series["id"], MONDAY, cancel=True)
    assert created.status_code == 201 and created.json()["status"] == "cancelled"
    other = await _materialise(client, world, series["id"], "2026-12-14T03:00:00Z")
    assert other.json()["status"] == "scheduled"
    cancelled = await _materialise(client, world, series["id"], "2026-12-14T03:00:00Z", cancel=True)
    assert cancelled.status_code == 200
    assert (cancelled.json()["number"], cancelled.json()["status"]) == (other.json()["number"], "cancelled")
    listed = (await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2026-12-20T00:00:00Z")).json()
    assert [o["status"] for o in listed["items"]] == ["cancelled", "cancelled"]


async def test_next_occurrence_skips_a_cancelled_one(client: AsyncClient, world: World) -> None:
    first = (datetime.now(UTC) + timedelta(days=2)).replace(hour=3, minute=0, second=0, microsecond=0)
    series = await _create(
        client,
        world,
        dtstart=first.isoformat(),
        timezone="Asia/Bangkok",
        recurrence={"freq": "daily"},
    )
    assert series["next_occurrence_at"] == first.isoformat().replace("+00:00", "Z")
    await _materialise(client, world, series["id"], first.isoformat(), cancel=True)
    again = await call(client, world, "author", "GET", f"{_base(world)}{series['id']}/")
    assert again.json()["next_occurrence_at"] == (first + timedelta(days=1)).isoformat().replace("+00:00", "Z")


async def test_materialising_a_time_that_is_not_an_occurrence_is_422(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    resp = await _materialise(client, world, series["id"], "2026-12-08T03:00:00Z")
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["code"] == "not_an_occurrence"
    paused = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_base(world)}{series['id']}/",
        json={"lock_version": series["lock_version"], "enabled": False},
    )
    assert paused.status_code == 200
    resp = await _materialise(client, world, series["id"], MONDAY)
    assert resp.json()["errors"][0]["code"] == "series_disabled"
    listed = (await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z")).json()
    assert listed["items"] == []


async def test_deleting_a_series_keeps_its_meetings(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series = await _create(client, world)
    meeting = (await _materialise(client, world, series["id"], MONDAY)).json()
    refused = await call(client, world, "author", "DELETE", f"{_base(world)}{series['id']}/")
    assert refused.status_code == 403
    resp = await call(client, world, "deleter", "DELETE", f"{_base(world)}{series['id']}/")
    assert resp.status_code == 204
    assert (await call(client, world, "author", "GET", f"{_base(world)}{series['id']}/")).status_code == 404
    kept = await call(client, world, "author", "GET", f"{world.base}{meeting['number']}/")
    assert kept.status_code == 200 and kept.json()["series_id"] is None


# ---------------------------------------------------------------------------
# Validation (criterion 6, first half)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"recurrence": {"freq": "weekly", "byday": ["XX"]}}, "recurrence"),
        ({"recurrence": {"freq": "monthly", "bysetpos": [1]}}, "recurrence"),
        ({"recurrence": {"freq": "daily", "count": 2, "until": "2027-01-01T00:00:00"}}, "recurrence"),
        ({"recurrence": {"freq": "hourly"}}, "recurrence.freq"),
        ({"timezone": "Mars/Olympus"}, "timezone"),
        ({"duration_minutes": 0}, "duration_minutes"),
        ({"name": "  "}, "name"),
    ],
)
async def test_invalid_series_is_422(client: AsyncClient, world: World, fields: dict, field: str) -> None:
    resp = await call(client, world, "author", "POST", _base(world), json=_weekly(**fields))
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"].startswith(field)


async def test_an_incoherent_rule_change_is_422_and_changes_nothing(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_base(world)}{series['id']}/",
        json={"lock_version": series["lock_version"], "recurrence": {"freq": "weekly", "byday": ["ZZ"]}},
    )
    assert resp.status_code == 422
    assert "Invalid recurrence rule" in resp.json()["errors"][0]["message"]
    stale = await call(
        client, world, "author", "PATCH", f"{_base(world)}{series['id']}/", json={"lock_version": 99, "name": "Other"}
    )
    assert stale.status_code == 409


@pytest.mark.parametrize(
    ("start", "end"),
    [("2026-12-01T00:00:00Z", "2027-12-03T00:00:00Z"), ("2026-12-10T00:00:00Z", "2026-12-01T00:00:00Z")],
)
async def test_occurrence_window_is_bounded(client: AsyncClient, world: World, start: str, end: str) -> None:
    series = await _create(client, world)
    resp = await _occurrences(client, world, series["id"], start, end)
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["field"] == "to"
    year = await _occurrences(client, world, series["id"], "2026-12-01T00:00:00Z", "2027-12-02T00:00:00Z")
    assert year.status_code == 200 and len(year.json()["items"]) == 52


async def test_people_and_topics_must_be_visible(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    hidden = await add_issue(db_session, world, "Hidden", private_by="manager")
    visible = await add_issue(db_session, world, "Visible")
    for fields in (
        {"topics": [f"{world.project.key}-{hidden.sequence_number}"]},
        {"topics": ["NOPE-1"]},
        {"participants": [{"user_id": 987654321}]},
        {"participants": [{"external_participant_id": 987654321}]},
    ):
        resp = await call(client, world, "author", "POST", _base(world), json=_weekly(**fields))
        assert resp.status_code == 422, (fields, resp.text)
    ok = await _create(client, world, topics=[f"{world.project.key}-{visible.sequence_number}"])
    assert [t["issue_ref"] for t in ok["topics"]] == [f"{world.project.key}-{visible.sequence_number}"]


# ---------------------------------------------------------------------------
# Who may read and write (criterion 6, second half)
# ---------------------------------------------------------------------------


async def test_a_restricted_series_is_404_for_non_participants(client: AsyncClient, world: World) -> None:
    series = await _create(
        client, world, name=SECRET_NAME, visibility="participants", participants=_users(world, "participant")
    )
    url = f"{_base(world)}{series['id']}/"
    paths = (url, f"{url}occurrences/", f"{url}agenda/")
    for who in ("member", "manager", "issues_only", "outsider"):
        for path in paths:
            resp = await call(client, world, who, "GET", path)
            assert resp.status_code == 404, (who, path, resp.text)
            assert SECRET_NAME not in resp.text
        listed = await call(client, world, who, "GET", _base(world))
        assert SECRET_NAME not in listed.text
    for who in ("participant", "author"):
        for path in paths:
            assert (await call(client, world, who, "GET", path)).status_code == 200, (who, path)
        listed = (await call(client, world, who, "GET", _base(world))).json()
        assert [s["name"] for s in listed["items"]] == [SECRET_NAME] and listed["total_count"] == 1
    for who in ("member", "manager"):
        resp = await call(client, world, who, "PATCH", url, json={"lock_version": 0, "name": "x"})
        assert resp.status_code == 404
        resp = await _materialise(client, world, series["id"], MONDAY, who=who)
        assert resp.status_code == 404


async def test_administrators_open_every_series(client: AsyncClient, world: World, admin_client: AsyncClient) -> None:
    series = await _create(client, world, visibility="participants", participants=_users(world, "participant"))
    resp = await admin_client.get(f"{_base(world)}{series['id']}/")
    assert resp.status_code == 200


async def test_writes_need_manage_meetings(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, "member", "POST", _base(world), json=_weekly())
    assert resp.status_code == 403
    series = await _create(client, world)
    url = f"{_base(world)}{series['id']}/"
    assert (await call(client, world, "member", "GET", url)).status_code == 200
    assert (await call(client, world, "member", "PATCH", url, json={"lock_version": 0, "name": "x"})).status_code == 403
    assert (await _materialise(client, world, series["id"], MONDAY, who="member")).status_code == 403
    assert (await call(client, world, "issues_only", "GET", url)).status_code == 404
    assert (await call(client, world, None, "GET", url)).status_code in (401, 404)


async def test_writes_record_the_principal(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    issue = await add_issue(db_session, world, "Standing")
    series = await _create(
        client,
        world,
        who="agent_for_author",
        participants=_users(world, "participant"),
        topics=[f"{world.project.key}-{issue.sequence_number}"],
    )
    participant = await db_session.scalar(
        select(MeetingSeriesParticipant).where(MeetingSeriesParticipant.series_id == series["id"])
    )
    topic = await db_session.scalar(select(MeetingSeriesTopic).where(MeetingSeriesTopic.series_id == series["id"]))
    for row in (participant, topic):
        assert row is not None
        assert row.origin == "agent"
        assert row.created_by_id == world.user("agent_for_author").id
        assert row.created_on_behalf_of_id == world.user("author").id
    audit = await db_session.scalar(
        only_own_audit_rows(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "meeting_series_created", SecurityAuditLog.resource_id == series["id"]
            )
        )
    )
    assert audit is not None
    assert audit.details["on_behalf_of"] == world.user("author").id
    assert "name" not in audit.details and series["name"] not in str(audit.details)


async def test_an_agent_is_bound_by_its_person(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    # ``agent`` (an editor) works for ``member`` (a viewer): its writes are refused for the person.
    resp = await call(client, world, "agent", "POST", _base(world), json=_weekly())
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"

    # A restricted series naming the agent but not its person: hidden from the agent, a write audited.
    series = await _create(
        client, world, name=SECRET_NAME, visibility="participants", participants=_users(world, "agent", "participant")
    )
    url = f"{_base(world)}{series['id']}/"
    await forget_audit_throttle()
    for method, path, body in (
        ("GET", url, None),
        ("GET", f"{url}occurrences/", None),
        ("GET", f"{url}agenda/", None),
        ("PATCH", url, {"lock_version": series["lock_version"], "name": "Taken"}),
    ):
        resp = await call(client, world, "agent", method, path, json=body)
        assert resp.status_code == 404, (method, path, resp.text)
        assert SECRET_NAME not in resp.text
    refusal = await db_session.scalar(
        only_own_audit_rows(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "on_behalf_of_refused",
                SecurityAuditLog.user_id == world.user("agent").id,
            )
        )
    )
    assert refusal is not None
    # As a whole number: the digits may also turn up inside another id (18 in 14187).
    assert re.search(rf"\b{series['id']}\b", str(refusal.details)) is None
    meetings = await db_session.scalar(select(Meeting.id).where(Meeting.series_id == series["id"]))
    assert meetings is None


# ---------------------------------------------------------------------------
# Review follow-ups: zone changes, local occurrence times, blank names, stale people
# ---------------------------------------------------------------------------


async def test_changing_only_the_zone_keeps_the_wall_clock_time(client: AsyncClient, world: World) -> None:
    series = await _create(
        client, world, recurrence={"freq": "weekly", "byday": ["MO"], "until": "2027-06-28T10:00:00"}
    )
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_base(world)}{series['id']}/",
        json={"lock_version": series["lock_version"], "timezone": "Europe/Berlin"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dtstart"] == "2026-12-07T09:00:00Z"  # 10:00 in Berlin (winter), as it was 10:00 in Bangkok
    until = datetime.fromisoformat(body["recurrence"]["until"])
    assert until == datetime(2027, 6, 28, 8, 0, tzinfo=UTC)  # 10:00 in Berlin (summer)
    listed = (await _occurrences(client, world, series["id"], "2027-06-20T00:00:00Z", "2027-07-10T00:00:00Z")).json()
    assert [o["starts_at"] for o in listed["items"]] == ["2027-06-21T08:00:00Z", "2027-06-28T08:00:00Z"]


async def test_an_occurrence_without_an_offset_is_local_time(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    created = await _materialise(client, world, series["id"], "2026-12-07T10:00:00")
    assert created.status_code == 201, created.text
    assert created.json()["occurrence_at"] == MONDAY
    url = f"{_base(world)}{series['id']}/agenda/"
    local = await call(client, world, "author", "GET", url, params={"occurrence_at": "2026-12-14T10:00:00"})
    assert local.status_code == 200 and local.json()["occurrence_at"] == "2026-12-14T03:00:00Z"
    wrong = await call(client, world, "author", "GET", url, params={"occurrence_at": "2026-12-15T10:00:00"})
    assert wrong.status_code == 422 and wrong.json()["errors"][0]["code"] == "not_an_occurrence"


async def test_a_blank_name_on_update_is_422(client: AsyncClient, world: World) -> None:
    series = await _create(client, world)
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_base(world)}{series['id']}/",
        json={"lock_version": series["lock_version"], "name": "   "},
    )
    assert resp.status_code == 422


async def test_materialising_leaves_out_people_who_can_no_longer_be_named(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series = await _create(client, world, participants=_users(world, "participant", "issues_only"))
    world.user("issues_only").status = "locked"
    await db_session.commit()
    meeting = (await _materialise(client, world, series["id"], MONDAY)).json()
    assert [p["user"]["login"] for p in meeting["participants"]] == [world.user("participant").login]


# ---------------------------------------------------------------------------
# External participants named by a series
# ---------------------------------------------------------------------------


async def _guest(client: AsyncClient, world: World, name: str) -> int:
    url = f"/api/v1/projects/{world.project.key}/external-participants/"
    resp = await call(client, world, "author", "POST", url, json={"name": name})
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def test_a_guest_of_a_restricted_series_is_hidden_and_protected(client: AsyncClient, world: World) -> None:
    guest = await _guest(client, world, "Kanya Srisuk")
    series = await _create(
        client,
        world,
        visibility="participants",
        participants=[*_users(world, "participant", "deleter"), {"external_participant_id": guest}],
    )
    directory = f"/api/v1/projects/{world.project.key}/external-participants/"
    hidden = await call(client, world, "manager", "GET", directory)
    assert "Kanya Srisuk" not in hidden.text
    assert (await call(client, world, "manager", "DELETE", f"{directory}{guest}/")).status_code == 404
    assert (
        await call(client, world, "manager", "PATCH", f"{directory}{guest}/", json={"name": "X"})
    ).status_code == 404
    seen = await call(client, world, "participant", "GET", directory)
    assert "Kanya Srisuk" in seen.text
    in_use = await call(client, world, "author", "DELETE", f"{directory}{guest}/")
    assert in_use.status_code == 409

    # A restricted meeting of the series that drops the guest does not prune them: the series still names them.
    meeting = (await _materialise(client, world, series["id"], MONDAY)).json()
    resp = await call(
        client, world, "author", "PUT", f"{world.base}{meeting['number']}/participants/", json={"participants": []}
    )
    assert resp.status_code == 200, resp.text
    again = (await call(client, world, "author", "GET", f"{_base(world)}{series['id']}/")).json()
    assert [p["external"]["id"] for p in again["participants"] if p["external"]] == [guest]

    # Deleting the restricted series prunes a guest nothing else names.
    assert (await call(client, world, "deleter", "DELETE", f"{_base(world)}{series['id']}/")).status_code == 204
    assert (await call(client, world, "author", "GET", f"{directory}{guest}/")).status_code == 404
