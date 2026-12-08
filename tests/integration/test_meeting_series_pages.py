"""The meeting series web pages: the list, the series page, the form, prepare and cancel, the agenda, speakers.

The world is :mod:`tests.integration.meeting_world` (prefix ``MSP``):
``author`` manages meetings (time zone ``Asia/Bangkok``), ``participant``
and ``member`` (UTC) only view them, ``outsider`` is no member. Series are
made through REST, as in production, at dates from next week on (the pages
list occurrences from now). Hidden things are checked to be absent from the
whole HTML, not only by status code, and occurrence dates are checked as
dates for each reader, not only rendered.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesSpeaker, MeetingSeriesTopic
from specivo.models.user import User
from specivo.schemas.meeting_series import AgendaActionItemOut
from specivo.services.auth_service import _make_access_token
from specivo.services.meeting_series_agenda import register_action_item_source, unregister_action_item_source
from tests.factories.lookups import StatusFactory
from tests.integration.meeting_world import World, add_issue, build_world, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

BANGKOK = ZoneInfo("Asia/Bangkok")
OPEN = "Weekly planning"
RESTRICTED = "Board compensation review"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MSP")
    await db_session.execute(
        update(User).where(User.id == w.user("author").id).values(timezone="Asia/Bangkok", language="en")
    )
    await db_session.execute(update(User).where(User.id == w.user("member").id).values(timezone="UTC", language="en"))
    await db_session.commit()
    return w


def next_monday() -> date:
    """The Monday of next week (at least 7 days ahead), so every occurrence of the tests is in the future."""
    today = datetime.now(BANGKOK).date()
    return today + timedelta(days=7 + (7 - today.weekday()) % 7)


def cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def get(client: AsyncClient, world: World, who: str, url: str) -> Response:
    return await client.get(url, cookies=cookies(world.user(who)), follow_redirects=False)


async def post_form(
    client: AsyncClient, world: World, who: str, url: str, data: Mapping[str, object] | Sequence[tuple[str, object]]
) -> Response:
    user = world.user(who)
    page = await client.get(f"/projects/{world.project.key}/meetings/", cookies=cookies(user))
    csrf = ""
    for key, value in page.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            csrf = value.split("=", 1)[1].split(";")[0].strip()
    body: dict[str, list[str]] = {"csrf_token": [csrf]}
    for key, value in data.items() if isinstance(data, Mapping) else data:
        body.setdefault(key, []).append(str(value))
    return await client.post(
        url,
        data=body,
        cookies={**cookies(user), "csrf_token": csrf},
        headers={"x-csrf-token": csrf},
        follow_redirects=False,
    )


def series_base(world: World) -> str:
    return f"/projects/{world.project.key}/meeting-series/"


def ref(world: World, issue: Issue) -> str:
    return f"{world.project.key}-{issue.sequence_number}"


async def make_series(client: AsyncClient, world: World, who: str = "author", **fields: object) -> dict:
    body = {
        "name": OPEN,
        "dtstart": f"{next_monday().isoformat()}T06:00:00",
        "timezone": "Asia/Bangkok",
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        **fields,
    }
    resp = await call(client, world, who, "POST", f"/api/v1/projects/{world.project.key}/meeting-series/", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def occurrence_at(n: int) -> str:
    """The n-th occurrence (from 0) of the default series as the pages post it: 06:00 Bangkok, 23:00Z the day before."""
    local = datetime.combine(next_monday() + timedelta(weeks=n), time(6, 0), BANGKOK)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def occurrence_rows(html: str) -> list[str]:
    return re.findall(r'data-testid="series-occurrence" data-at="([^"]+)"', html)


def occurrence_block(html: str, at: str) -> str:
    start = html.index(f'data-at="{at}"')
    end = html.find('data-testid="series-occurrence"', start + 10)
    return html[start : end if end != -1 else len(html)]


async def close_issue(db: AsyncSession, world: World, issue: Issue) -> None:
    closed = StatusFactory.build(name=f"{world.prefix} Closed", position=9, category="closed")
    db.add(closed)
    await db.flush()
    issue.status_id = closed.id
    await db.commit()


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


async def test_list_page_and_form_by_reader(client: AsyncClient, world: World) -> None:
    open_series = await make_series(client, world)
    hidden = await make_series(
        client,
        world,
        name=RESTRICTED,
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )

    member = await get(client, world, "member", series_base(world))
    assert member.status_code == 200, member.text
    assert member.headers["cache-control"] == "private, no-store"
    assert OPEN in member.text
    assert RESTRICTED not in member.text
    assert f"/meeting-series/{hidden['id']}/" not in member.text
    assert 'data-testid="series-new"' not in member.text

    participant = await get(client, world, "participant", series_base(world))
    assert RESTRICTED in participant.text and OPEN in participant.text

    author = await get(client, world, "author", series_base(world))
    assert 'data-testid="series-new"' in author.text

    # The restricted series: 404 for a non-participant, its name nowhere; open for a participant.
    page = await get(client, world, "member", f"{series_base(world)}{hidden['id']}/")
    assert page.status_code == 404
    assert RESTRICTED not in page.text
    assert (await get(client, world, "participant", f"{series_base(world)}{hidden['id']}/")).status_code == 200

    # Viewers read the series page without write controls; the form is 403 for them.
    page = await get(client, world, "member", f"{series_base(world)}{open_series['id']}/")
    assert page.status_code == 200
    assert 'data-testid="occurrence-prepare"' not in page.text
    assert 'data-testid="series-edit"' not in page.text
    assert (await get(client, world, "member", f"{series_base(world)}new/")).status_code == 403
    assert (await get(client, world, "member", f"{series_base(world)}{open_series['id']}/edit/")).status_code == 403
    prepare = await post_form(
        client,
        world,
        "member",
        f"{series_base(world)}{open_series['id']}/occurrences/",
        {"occurrence_at": occurrence_at(0), "action": "prepare"},
    )
    assert prepare.status_code == 403

    # Outsiders and members without view_meetings get 404 everywhere.
    for who in ("outsider", "issues_only"):
        assert (await get(client, world, who, series_base(world))).status_code == 404
        assert (await get(client, world, who, f"{series_base(world)}{open_series['id']}/")).status_code == 404

    # The meetings list links to the series list.
    meetings = await get(client, world, "member", f"/projects/{world.project.key}/meetings/")
    assert 'data-testid="meeting-series-list-link"' in meetings.text


# ---------------------------------------------------------------------------
# The form and the occurrences in each reader's zone
# ---------------------------------------------------------------------------


async def test_form_creates_weekly_series_and_occurrences_are_on_each_readers_day(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    form = await get(client, world, "author", f"{series_base(world)}new/")
    assert form.status_code == 200
    assert 'value="Asia/Bangkok"' in form.text  # the reader's zone by default
    assert 'name="freq"' in form.text and 'data-testid="recurrence-weekdays"' in form.text

    first = next_monday()
    resp = await post_form(
        client,
        world,
        "author",
        f"{series_base(world)}new/",
        [
            ("name", OPEN),
            ("date", first.isoformat()),
            ("start_time", "06:00"),
            ("duration_minutes", "45"),
            ("timezone", "Asia/Bangkok"),
            ("freq", "weekly"),
            ("interval", "1"),
            ("byday", "MO"),
            ("ends", "count"),
            ("count", "5"),
            ("visibility", "project"),
            ("enabled", "1"),
            ("participant", f"u:attendee:{world.user('member').id}"),
            ("participant_label", "Member"),
        ],
    )
    assert resp.status_code == 303, resp.text
    series = await db_session.scalar(select(MeetingSeries).where(MeetingSeries.project_id == world.project.id))
    assert series is not None
    assert resp.headers["location"].endswith(f"/meeting-series/{series.id}/?notice=created")
    assert series.recurrence == {"freq": "weekly", "interval": 1, "byday": ["MO"], "count": 5}
    assert series.duration_minutes == 45
    assert series.dtstart.astimezone(BANGKOK) == datetime.combine(first, time(6, 0), BANGKOK)

    url = f"{series_base(world)}{series.id}/"
    author = await get(client, world, "author", url)
    assert "Every week on Monday at 06:00 (Asia/Bangkok), 5 times" in author.text
    assert occurrence_rows(author.text) == [occurrence_at(n) for n in range(5)]
    # Bangkok reader: Monday 06:00, no bracketed zone (it is the series' own).
    block = occurrence_block(author.text, occurrence_at(0))
    monday = first.strftime("%a, %b %-d, %Y")
    assert monday in block
    assert "06:00" in block and "06:45" in block and "Asia/Bangkok" in block
    assert 'data-testid="meeting-planned"' not in block

    # UTC reader: Sunday 23:00, with the series' own 06:00 Asia/Bangkok in brackets.
    member = await get(client, world, "member", url)
    block = occurrence_block(member.text, occurrence_at(0))
    sunday = (first - timedelta(days=1)).strftime("%a, %b %-d, %Y")
    assert sunday in block and monday not in block.split('data-testid="meeting-planned"')[0]
    assert "23:00" in block and "23:45" in block
    planned = re.search(r'data-testid="meeting-planned">\((.*?)\)', block, re.S)
    assert planned is not None
    assert "06:00" in planned.group(1) and "Asia/Bangkok" in planned.group(1)

    # The edit form comes back with the series' values in its own zone.
    edit = await get(client, world, "author", f"{url}edit/")
    assert edit.status_code == 200
    assert f'value="{first.isoformat()}"' in edit.text and 'value="06:00"' in edit.text
    assert '"count": "5"' in edit.text and '"ends": "count"' in edit.text


async def test_form_errors_come_back_with_what_was_typed(client: AsyncClient, world: World) -> None:
    resp = await post_form(
        client,
        world,
        "author",
        f"{series_base(world)}new/",
        {
            "name": "",
            "date": next_monday().isoformat(),
            "start_time": "10:00",
            "duration_minutes": "30",
            "timezone": "Asia/Bangkok",
            "freq": "weekly",
            "interval": "0",
            "location": "Room <b>4</b>",
        },
    )
    assert resp.status_code == 422
    assert 'data-testid="recurrence-error-interval"' in resp.text
    assert "Room &lt;b&gt;4&lt;/b&gt;" in resp.text

    resp = await post_form(
        client,
        world,
        "author",
        f"{series_base(world)}new/",
        {
            "name": "",
            "date": next_monday().isoformat(),
            "start_time": "10:00",
            "duration_minutes": "30",
            "timezone": "Asia/Bangkok",
            "freq": "weekly",
            "interval": "1",
        },
    )
    assert resp.status_code == 422
    assert 'data-testid="series-error-name"' in resp.text

    # A doubled minus sign is a form error, not a server error.
    resp = await post_form(
        client,
        world,
        "author",
        f"{series_base(world)}new/",
        {
            "name": "Monthly review",
            "date": next_monday().isoformat(),
            "start_time": "10:00",
            "duration_minutes": "30",
            "timezone": "Asia/Bangkok",
            "freq": "monthly",
            "interval": "--1",
        },
    )
    assert resp.status_code == 422
    assert 'data-testid="recurrence-error-interval"' in resp.text


async def test_edit_keeps_a_standing_topic_the_editor_cannot_see(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    shared = await add_issue(db_session, world, "Shared")
    private = await add_issue(db_session, world, "Private topic", private_by="manager")
    series = await make_series(client, world, who="manager", topics=[ref(world, shared), ref(world, private)])
    url = f"{series_base(world)}{series['id']}/edit/"
    edit = await get(client, world, "author", url)
    assert ref(world, private) not in edit.text
    resp = await post_form(
        client,
        world,
        "author",
        url,
        [
            ("lock_version", str(series["lock_version"])),
            ("name", "Weekly planning, renamed"),
            ("date", next_monday().isoformat()),
            ("start_time", "06:00"),
            ("duration_minutes", "60"),
            ("timezone", "Asia/Bangkok"),
            ("freq", "weekly"),
            ("interval", "1"),
            ("byday", "MO"),
            ("ends", "never"),
            ("visibility", "project"),
            ("enabled", "1"),
            ("topic", ref(world, shared)),
        ],
    )
    assert resp.status_code == 303, resp.text
    query = select(MeetingSeriesTopic.issue_id).where(MeetingSeriesTopic.series_id == series["id"])
    topics = set(await db_session.scalars(query))
    assert topics == {shared.id, private.id}


# ---------------------------------------------------------------------------
# Prepare, cancel, the agenda
# ---------------------------------------------------------------------------


async def test_prepare_is_idempotent_and_cancel_removes_prepare(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series = await make_series(client, world)
    url = f"{series_base(world)}{series['id']}/"
    first = await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "prepare"}
    )
    assert first.status_code == 303, first.text
    again = await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "prepare"}
    )
    assert again.headers["location"] == first.headers["location"]
    count = await db_session.scalar(select(Meeting.id).where(Meeting.series_id == series["id"]).limit(2).offset(1))
    assert count is None  # one meeting only
    number = int(first.headers["location"].rstrip("/").split("/")[-1])

    cancel = await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(1), "action": "cancel"}
    )
    assert cancel.status_code == 303
    assert cancel.headers["location"].endswith("?notice=cancelled")

    page = await get(client, world, "author", url)
    prepared = occurrence_block(page.text, occurrence_at(0))
    assert f"/meetings/{number}/" in prepared and 'data-testid="occurrence-prepare"' in prepared
    cancelled = occurrence_block(page.text, occurrence_at(1))
    assert 'data-status="cancelled"' in cancelled
    assert 'data-testid="occurrence-prepare"' not in cancelled
    assert 'data-testid="occurrence-cancel"' not in cancelled
    virtual = occurrence_block(page.text, occurrence_at(2))
    assert 'data-testid="occurrence-prepare"' in virtual and "Prepare" in virtual

    # A time that is not an occurrence is refused with a message, nothing created.
    off = await post_form(
        client,
        world,
        "author",
        f"{url}occurrences/",
        {"occurrence_at": occurrence_at(2).replace("23:00", "22:00"), "action": "prepare"},
    )
    assert off.status_code == 303 and off.headers["location"].endswith("?error=occurrence")

    # A held meeting cannot be cancelled: the page says so, the meeting stays held.
    await db_session.execute(update(Meeting).where(Meeting.number == number).values(status="held"))
    await db_session.commit()
    held = await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "cancel"}
    )
    assert held.status_code == 303 and held.headers["location"].endswith("?error=held")
    status = await db_session.scalar(
        select(Meeting.status).where(Meeting.series_id == series["id"], Meeting.number == number)
    )
    assert status == "held"


async def test_stale_or_junk_agenda_link_falls_back_to_the_next_meeting(client: AsyncClient, world: World) -> None:
    series = await make_series(client, world)
    url = f"{series_base(world)}{series['id']}/"
    for value in (occurrence_at(1).replace("23:00", "22:00"), "not-a-time", "9999-12-31T23:59:59-23:59"):
        page = await get(client, world, "member", f"{url}?agenda={value}")
        assert page.status_code == 200, value
        assert 'data-testid="series-error"' in page.text
        assert 'data-testid="agenda"' in page.text


async def test_list_pages(client: AsyncClient, world: World) -> None:
    for n in range(3):
        await make_series(client, world, name=f"Standup {n}")
    first = await get(client, world, "member", f"{series_base(world)}?per_page=2")
    assert first.status_code == 200
    assert first.text.count('data-testid="series-row"') == 2
    assert "sp-pagination" in first.text
    second = await get(client, world, "member", f"{series_base(world)}?per_page=2&page=2")
    assert second.text.count('data-testid="series-row"') == 1


async def test_agenda_hides_issues_the_reader_may_not_see_and_closed_ones(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    topic = await add_issue(db_session, world, "Budget topic")
    private = await add_issue(db_session, world, "Private topic", private_by="manager")
    linked = await add_issue(db_session, world, "Follow-up")
    series = await make_series(client, world, who="manager", topics=[ref(world, topic), ref(world, private)])
    url = f"{series_base(world)}{series['id']}/"
    prepared = await post_form(
        client, world, "manager", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "prepare"}
    )
    number = int(prepared.headers["location"].rstrip("/").split("/")[-1])
    resp = await call(
        client, world, "manager", "POST", f"{world.base}{number}/links/", json={"target": ref(world, linked)}
    )
    assert resp.status_code == 201, resp.text

    # The agenda of the second occurrence: the topic, and the open issue of the previous meeting.
    agenda_url = f"{url}?agenda={occurrence_at(1)}"
    member = await get(client, world, "member", agenda_url)
    assert member.status_code == 200
    assert ref(world, topic) in member.text
    assert ref(world, private) not in member.text
    assert "Private topic subject" not in member.text
    assert re.search(rf'data-testid="agenda-previous-issue" data-ref="{ref(world, linked)}"', member.text)
    assert 'data-testid="agenda-status"' in member.text and f"{world.prefix} New" in member.text

    manager = await get(client, world, "manager", agenda_url)
    assert ref(world, private) in manager.text

    # Closed: gone from the agenda.
    await close_issue(db_session, world, linked)
    member = await get(client, world, "member", agenda_url)
    assert ref(world, linked) not in member.text.split('id="sp-series-agenda"')[1].split("sp-series-past")[0]

    # The meeting page: part of the series, with its agenda before it is held.
    meeting = await get(client, world, "member", f"/projects/{world.project.key}/meetings/{number}/")
    assert 'data-testid="meeting-series-place"' in meeting.text
    assert 'data-testid="meeting-series-agenda"' in meeting.text
    assert ref(world, topic) in meeting.text and ref(world, private) not in meeting.text


@pytest.fixture
async def action_items() -> AsyncIterator[None]:
    """An action item source: one open item per earlier meeting."""

    async def source(_session: AsyncSession, meeting_ids: Sequence[int], _reader: User) -> list[AgendaActionItemOut]:
        return [
            AgendaActionItemOut(id=mid, meeting_ref=f"meeting:MSP/{mid}", text="Send the minutes")
            for mid in meeting_ids
        ]

    register_action_item_source(source)
    yield
    unregister_action_item_source(source)


async def test_agenda_shows_action_items_of_earlier_meetings(
    client: AsyncClient, world: World, action_items: None
) -> None:
    series = await make_series(client, world)
    url = f"{series_base(world)}{series['id']}/"
    await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "prepare"}
    )
    later = await get(client, world, "member", f"{url}?agenda={occurrence_at(1)}")
    assert 'data-testid="agenda-action"' in later.text and "Send the minutes" in later.text
    first = await get(client, world, "member", url)
    assert 'data-testid="agenda-action"' not in first.text


async def test_meeting_page_of_a_hidden_series_says_nothing_of_it(client: AsyncClient, world: World) -> None:
    series = await make_series(
        client,
        world,
        name=RESTRICTED,
        title="Weekly sync",
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )
    url = f"{series_base(world)}{series['id']}/"
    prepared = await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "prepare"}
    )
    number = int(prepared.headers["location"].rstrip("/").split("/")[-1])
    # The meeting is opened to the project; the series stays restricted.
    current = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/",
        json={"visibility": "project", "lock_version": current["lock_version"]},
    )
    assert resp.status_code == 200, resp.text
    page = await get(client, world, "member", f"/projects/{world.project.key}/meetings/{number}/")
    assert page.status_code == 200
    assert RESTRICTED not in page.text
    assert 'data-testid="meeting-series-place"' not in page.text
    assert f"/meeting-series/{series['id']}/" not in page.text


# ---------------------------------------------------------------------------
# The meetings list filter, the speakers, the topic search
# ---------------------------------------------------------------------------


async def test_meetings_list_series_filter(client: AsyncClient, world: World) -> None:
    series = await make_series(client, world)
    hidden = await make_series(
        client, world, name=RESTRICTED, visibility="participants", participants=[{"user_id": world.user("author").id}]
    )
    url = f"{series_base(world)}{series['id']}/"
    await post_form(
        client, world, "author", f"{url}occurrences/", {"occurrence_at": occurrence_at(0), "action": "prepare"}
    )
    other = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={"title": "One-off review", "starts_at": f"{next_monday().isoformat()}T09:00:00", "timezone": "UTC"},
    )
    assert other.status_code == 201

    meetings = f"/projects/{world.project.key}/meetings/"
    everything = await get(client, world, "member", meetings)
    assert "One-off review" in everything.text and OPEN in everything.text
    filtered = await get(client, world, "member", f"{meetings}?series={series['id']}")
    assert OPEN in filtered.text and "One-off review" not in filtered.text
    assert 'data-filter-chip="series"' in filtered.text

    # A series the reader may not open filters to nothing, and is not named.
    unknown = await get(client, world, "member", f"{meetings}?series={hidden['id']}")
    assert unknown.status_code == 200
    assert RESTRICTED not in unknown.text and "One-off review" not in unknown.text and "Unknown series" in unknown.text

    # The series suggestions come from the REST list, filtered by name.
    found = await call(
        client, world, "member", "GET", f"/api/v1/projects/{world.project.key}/meeting-series/", params={"q": "week"}
    )
    assert [item["name"] for item in found.json()["items"]] == [OPEN]


async def test_remembered_speakers_listed_and_forgotten(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series = await make_series(client, world)
    db_session.add(
        MeetingSeriesSpeaker(series_id=series["id"], label_normalized="speaker 2", user_id=world.user("member").id)
    )
    await db_session.commit()
    memory_id = await db_session.scalar(
        select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.series_id == series["id"])
    )
    url = f"{series_base(world)}{series['id']}/"
    page = await get(client, world, "member", url)
    assert 'data-label="speaker 2"' in page.text and "MSP member" in page.text
    assert 'data-testid="series-speaker-forget"' not in page.text

    denied = await post_form(client, world, "member", f"{url}speakers/{memory_id}/delete/", {})
    assert denied.status_code == 403
    done = await post_form(client, world, "author", f"{url}speakers/{memory_id}/delete/", {})
    assert done.status_code == 303
    assert await db_session.scalar(select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.id == memory_id)) is None
    missing = await post_form(client, world, "author", f"{url}speakers/{memory_id}/delete/", {})
    assert missing.status_code == 404


async def test_topic_search(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Budget review")
    private = await add_issue(db_session, world, "Budget secret", private_by="manager")
    resp = await get(client, world, "author", f"{series_base(world)}topics/?q=budget")
    assert resp.status_code == 200
    keys = [row["key"] for row in resp.json()]
    assert f"{world.project.key}-1" in keys and ref(world, private) not in keys
    assert (await get(client, world, "member", f"{series_base(world)}topics/?q=budget")).status_code == 403
