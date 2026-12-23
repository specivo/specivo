"""Meetings that end on a later day, on the meeting page, the list, the calendar and in the ICS feed.

The world is :mod:`tests.integration.meeting_calendar_world`: ``participant``
reads in ``Asia/Bangkok``, ``member`` in UTC. Meetings are made over REST.
The 30-hour meeting runs from 10:00 on Thursday 10 December to 16:00 on
Friday in Bangkok (03:00 Thursday to 09:00 Friday in UTC).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.ics_service import feed_host
from tests.ics_helpers import by_uid
from tests.ics_helpers import parse as parse_ics
from tests.integration.calendar_html import parse
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.meeting_calendar_world import (  # noqa: F401
    build_calendar_meetings_world,
    frozen_clock,
    meeting,
    page,
)
from tests.integration.meeting_world import World

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

WHEN = re.compile(r'<span class="sp-meeting-when" data-testid="meeting-when">(.*?)</span>\s*</p>', re.S)
ROW_WHEN = re.compile(r'data-testid="meeting-row-when">(.*?)</span>\s*(<span class="sp-meeting-location|</div>)', re.S)
HEAD_DAY = re.compile(r'<p class="sp-meeting-head-when">\s*<span>(.*?)</span>', re.S)


@pytest.fixture
async def world(db_session: AsyncSession, frozen_clock) -> World:  # noqa: F811
    return await build_calendar_meetings_world(db_session, "MED")


def _everyone(world: World) -> list[dict]:
    return [{"user_id": world.user("participant").id}, {"user_id": world.user("member").id}]


async def _long(client: AsyncClient, world: World) -> dict:
    return await meeting(
        client,
        world,
        title="Release weekend",
        starts_at="2026-12-10T10:00:00",
        ends_at="2026-12-11T16:00:00",
        participants=_everyone(world),
    )


def _text(html: str) -> str:
    """The visible text of an HTML fragment, tags dropped and spaces collapsed."""
    plain = re.sub(r"<[^>]+>", " ", html).replace("&ndash;", "–")
    return " ".join(plain.split())


async def _header(client: AsyncClient, world: World, who: str, number: int) -> tuple[str, str]:
    resp = await page(client, world.user(who), f"/projects/{world.project.key}/meetings/{number}/")
    assert resp.status_code == 200, resp.text
    day, when = HEAD_DAY.search(resp.text), WHEN.search(resp.text)
    assert day and when, resp.text
    return day.group(1), _text(when.group(1))


async def _row(client: AsyncClient, world: World, who: str) -> str:
    resp = await page(client, world.user(who), f"/projects/{world.project.key}/meetings/")
    assert resp.status_code == 200, resp.text
    row = ROW_WHEN.search(resp.text)
    assert row, resp.text
    return _text(row.group(1))


# ---------------------------------------------------------------------------
# Meeting page and list
# ---------------------------------------------------------------------------


async def test_a_thirty_hour_meeting_names_its_end_day_for_a_bangkok_reader(client: AsyncClient, world: World) -> None:
    made = await _long(client, world)
    day, when = await _header(client, world, "participant", made["number"])
    assert day == "Thu, Dec 10, 2026"
    assert when == "10:00 – Fri, Dec 11, 16:00 Asia/Bangkok"
    assert await _row(client, world, "participant") == "10:00 – Fri, Dec 11, 16:00 Asia/Bangkok"


async def test_a_thirty_hour_meeting_for_a_utc_reader_names_the_end_day_on_both_lines(
    client: AsyncClient, world: World
) -> None:
    made = await _long(client, world)
    day, when = await _header(client, world, "member", made["number"])
    assert day == "Thu, Dec 10, 2026"
    assert when == "03:00 – Fri, Dec 11, 09:00 UTC (Thu, Dec 10, 2026, 10:00 – Fri, Dec 11, 16:00 Asia/Bangkok)"
    assert await _row(client, world, "member") == when


async def test_a_thai_reader_reads_the_end_day_in_thai(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    world.user("participant").language = "th"
    await db_session.commit()
    made = await _long(client, world)
    day, when = await _header(client, world, "participant", made["number"])
    assert day == "พฤหัส 10 ธ.ค. 2026"
    assert when == "10:00 – ศุกร์ 11 ธ.ค. 16:00 Asia/Bangkok"


async def test_an_overnight_meeting_shows_the_end_day_where_it_crosses_midnight(
    client: AsyncClient, world: World
) -> None:
    # 22:00-02:00 in Bangkok is 15:00-19:00 on one day in UTC.
    made = await meeting(
        client,
        world,
        title="Night deploy",
        starts_at="2026-12-10T22:00:00",
        ends_at="2026-12-11T02:00:00",
        participants=_everyone(world),
    )
    _day, bangkok = await _header(client, world, "participant", made["number"])
    assert bangkok == "22:00 – Fri, Dec 11, 02:00 Asia/Bangkok"
    _day, utc = await _header(client, world, "member", made["number"])
    assert utc == "15:00–19:00 UTC (Thu, Dec 10, 2026, 22:00 – Fri, Dec 11, 02:00 Asia/Bangkok)"


async def test_a_same_day_utc_meeting_becomes_overnight_for_a_bangkok_reader(client: AsyncClient, world: World) -> None:
    made = await meeting(
        client,
        world,
        title="Vendor call",
        starts_at="2026-12-10T15:00:00",
        ends_at="2026-12-10T18:00:00",
        timezone="UTC",
        participants=_everyone(world),
    )
    _day, bangkok = await _header(client, world, "participant", made["number"])
    assert bangkok == "22:00 – Fri, Dec 11, 01:00 Asia/Bangkok (15:00–18:00 UTC)"
    _day, utc = await _header(client, world, "member", made["number"])
    assert utc == "15:00–18:00 UTC"


async def test_a_same_day_meeting_reads_as_before(client: AsyncClient, world: World) -> None:
    made = await meeting(client, world, participants=_everyone(world))
    _day, bangkok = await _header(client, world, "participant", made["number"])
    assert bangkok == "10:00–10:45 Asia/Bangkok"
    _day, utc = await _header(client, world, "member", made["number"])
    assert utc == "03:00–03:45 UTC (10:00–10:45 Asia/Bangkok)"


# ---------------------------------------------------------------------------
# Calendar: the agenda list and the week's block
# ---------------------------------------------------------------------------


async def test_the_calendar_agenda_names_the_end_day(client: AsyncClient, world: World) -> None:
    made = await _long(client, world)
    readers = (("participant", ["10:00", "Fri, Dec 11, 16:00"]), ("member", ["03:00", "Fri, Dec 11, 09:00"]))
    for who, expected in readers:
        resp = await page(client, world.user(who), "/calendar/?date=2026-12-09")
        assert resp.status_code == 200, resp.text
        tree = parse(resp.text)
        item = next(node for node in tree.find_all(data_testid="cal-item") if node.attrs.get("data-ref") == made["ref"])
        times = [node for node in item.iter() if node.tag == "time"]
        assert [node.all_text().strip() for node in times] == expected
        assert [node.attrs["datetime"] for node in times] == ["2026-12-10T03:00:00+00:00", "2026-12-11T09:00:00+00:00"]


async def test_the_week_block_says_until_the_end_day(client: AsyncClient, world: World) -> None:
    await _long(client, world)
    html = (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-10")).text
    tree = parse(html)
    column = next(
        node for node in tree.find_all(data_testid="cal-hours")[0].iter() if node.attrs.get("data-date") == "2026-12-10"
    )
    (block,) = column.find_all(data_testid="cal-block")
    text = " ".join(block.all_text().split())
    assert "until Fri, Dec 11, 16:00" in text
    # The visible end takes its own line (sp-cal-block-end-day), so the day is not cut off mid-text.
    ends = [node for node in block.iter() if node.has_class("sp-cal-block-end-day")]
    assert len(ends) == 1 and "Fri, Dec 11, 16:00" in ends[0].all_text()


async def test_a_same_day_week_block_keeps_its_time_only(client: AsyncClient, world: World) -> None:
    await meeting(client, world, participants=_everyone(world))
    html = (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    assert "until 10:45" in " ".join(parse(html).all_text().split())


# ---------------------------------------------------------------------------
# ICS: the real end instant
# ---------------------------------------------------------------------------


async def test_the_ics_event_ends_on_the_later_day(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    made = await _long(client, world)
    _feed, token = await make_feed(db_session, world.user("participant"))
    resp = await fetch(client, token)
    assert resp.status_code == 200, resp.text

    event = by_uid(parse_ics(resp.content))[f"meeting-{made['id']}@{feed_host()}"]
    assert event.decoded("dtstart") == datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
    assert event.decoded("dtend") == datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
