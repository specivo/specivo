"""Meetings on the agenda (REST and its text) and on the calendar pages: times in each reader's zone,
series occurrences once each, cancelled and moved occurrences, scopes, and the week's hour grid.

The world is :mod:`tests.integration.meeting_calendar_world`: ``participant``
is in Bangkok, ``member`` in UTC. Month cells are found by ``data-date``,
week blocks by the hour row they are placed on.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.mcp.tools.agenda import agenda_text
from specivo.services.calendar_service import CalendarService
from tests.integration.calendar_html import bar_refs, bars, cells, parse
from tests.integration.meeting_calendar_world import (  # noqa: F401
    agenda,
    build_calendar_meetings_world,
    frozen_clock,
    materialise,
    meeting,
    page,
    patch_meeting,
    series,
)
from tests.integration.meeting_world import World, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, frozen_clock) -> World:  # noqa: F811
    return await build_calendar_meetings_world(db_session, "MCL")


def _meetings(resp) -> list[dict]:
    assert resp.status_code == 200, resp.text
    return [item for item in resp.json()["items"] if item["kind"] == "meeting"]


# ---------------------------------------------------------------------------
# Agenda: local times, the day, the zone
# ---------------------------------------------------------------------------


async def test_agenda_lists_a_meeting_at_each_readers_local_time_and_day(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await meeting(
        client, world, participants=[{"user_id": world.user("participant").id}, {"user_id": world.user("member").id}]
    )
    # 06:30 in Bangkok is 23:30 the day before in UTC.
    early = await meeting(
        client,
        world,
        title="Early review",
        starts_at="2026-12-04T06:30:00",
        ends_at="2026-12-04T07:00:00",
        participants=[{"user_id": world.user("participant").id}, {"user_id": world.user("member").id}],
    )

    bangkok = _meetings(await agenda(client, world, "participant", "2026-12-01", "2026-12-08"))
    utc = _meetings(await agenda(client, world, "member", "2026-12-01", "2026-12-08"))
    for items in (bangkok, utc):
        sync = next(item for item in items if item["ref"] == made["ref"])
        assert sync["start"] == "2026-12-03T03:00:00+00:00" and sync["end"] == "2026-12-03T03:45:00+00:00"
        assert sync["timezone"] == "Asia/Bangkok" and sync["all_day"] is False
        assert sync["url"] == f"/projects/{world.project.key}/meetings/{made['number']}/"
    assert {item["ref"]: item["date"] for item in bangkok} == {made["ref"]: "2026-12-03", early["ref"]: "2026-12-04"}
    assert {item["ref"]: item["date"] for item in utc} == {made["ref"]: "2026-12-03", early["ref"]: "2026-12-03"}


async def test_agenda_text_gives_local_start_end_and_zone(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    both = [{"user_id": world.user("participant").id}, {"user_id": world.user("member").id}]
    made = await meeting(client, world, participants=both)
    service = CalendarService()
    window = TimeWindow(since=datetime(2026, 12, 2, tzinfo=UTC), until=datetime(2026, 12, 6, tzinfo=UTC))

    text = agenda_text(await service.items(db_session, world.user("participant"), "me", window, ["meeting"]))
    assert f"  10:00-10:45 {made['ref']} Weekly sync (Asia/Bangkok)" in text.splitlines()
    assert "2026-12-03 Thu" in text.splitlines()

    text = agenda_text(await service.items(db_session, world.user("member"), "me", window, ["meeting"]))
    assert f"  03:00-03:45 {made['ref']} Weekly sync (UTC; 10:00-10:45 Asia/Bangkok)" in text.splitlines()


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------


async def test_scope_me_is_the_meetings_the_reader_takes_part_in_and_a_project_every_one_they_may_open(
    client: AsyncClient, world: World
) -> None:
    made = await meeting(client, world)
    planned = await series(client, world)

    mine = _meetings(await agenda(client, world, "participant", "2026-12-01", "2026-12-08"))
    assert [item["ref"] for item in mine if item["ref"]] == [made["ref"]]
    assert [item["series_id"] for item in mine if not item["ref"]] == [planned["id"]]

    # The member takes part in neither, but may open both in the project.
    assert _meetings(await agenda(client, world, "member", "2026-12-01", "2026-12-08")) == []
    scope = f"project:{world.project.key}"
    project = _meetings(await agenda(client, world, "member", "2026-12-01", "2026-12-08", scope))
    assert {item["ref"] for item in project} == {made["ref"], None}
    assert {item.get("series_id") for item in project} == {None, planned["id"]}


# ---------------------------------------------------------------------------
# Series: virtual and materialised occurrences, once each
# ---------------------------------------------------------------------------


async def test_a_weekly_series_is_on_every_monday_once_with_its_one_meeting(client: AsyncClient, world: World) -> None:
    planned = await series(client, world)
    held = await materialise(client, world, planned["id"], "2026-12-07T03:00:00Z")

    resp = await page(client, world.user("participant"), "/calendar/?view=month&date=2026-12-01")
    assert resp.status_code == 200, resp.text
    grid = cells(resp.text)
    mondays = ["2026-11-30", "2026-12-07", "2026-12-14", "2026-12-21", "2026-12-28"]
    for day, cell in grid.items():
        found = [bar for bar in bars(cell) if bar.attrs.get("data-kind") == "meeting"]
        assert len(found) == (1 if day in mondays else 0), day
    on_seventh = [bar for bar in bars(grid["2026-12-07"]) if bar.attrs.get("data-kind") == "meeting"]
    assert on_seventh[0].attrs.get("data-ref") == held["ref"]
    # The month shows the time, in the reader's zone.
    assert "10:00" in on_seventh[0].all_text()

    items = _meetings(await agenda(client, world, "participant", "2026-12-01", "2027-01-01"))
    assert [item["start"][:10] for item in items] == ["2026-12-07", "2026-12-14", "2026-12-21", "2026-12-28"]
    assert [item["ref"] for item in items] == [held["ref"], None, None, None]


async def test_cancelled_occurrences_are_left_out_and_moved_ones_shown_at_their_new_time_only(
    client: AsyncClient, world: World
) -> None:
    planned = await series(client, world)
    await materialise(client, world, planned["id"], "2026-12-14T03:00:00Z", cancel=True)
    moved = await materialise(client, world, planned["id"], "2026-12-21T03:00:00Z")
    await patch_meeting(client, world, moved, starts_at="2026-12-22T14:00:00", ends_at="2026-12-22T15:00:00")

    items = _meetings(await agenda(client, world, "participant", "2026-12-01", "2027-01-01"))
    assert [(item["date"], item["ref"]) for item in items] == [
        ("2026-12-07", None),
        ("2026-12-22", moved["ref"]),
        ("2026-12-28", None),
    ]
    # A paused series lists no occurrences; its meeting stays.
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{planned['id']}/"
    current = (await call(client, world, "manager", "GET", url)).json()
    resp = await call(
        client, world, "manager", "PATCH", url, json={"lock_version": current["lock_version"], "enabled": False}
    )
    assert resp.status_code == 200, resp.text
    items = _meetings(await agenda(client, world, "participant", "2026-12-01", "2027-01-01"))
    assert [item["ref"] for item in items] == [moved["ref"]]


# ---------------------------------------------------------------------------
# Week: timed blocks on the right hour row for the reader's zone
# ---------------------------------------------------------------------------


def _week_blocks(html: str) -> tuple[list[str], dict[str, list[dict[str, str]]]]:
    """The hour labels of the gutter, and each day's blocks with their row, rows, lane and lanes."""
    tree = parse(html)
    hours_nodes = tree.find_all(data_testid="cal-hours")
    assert len(hours_nodes) == 1, "the week has an hour grid"
    labels = [node.text[0] for node in hours_nodes[0].iter() if node.has_class("sp-cal-hour")]
    days: dict[str, list[dict[str, str]]] = {}
    for column in hours_nodes[0].iter():
        if column.has_class("sp-cal-hours-day"):
            found = []
            for block in column.find_all(data_testid="cal-block"):
                style = dict(re.findall(r"--sp-cal-([a-z]+):\s*(\d+)", block.attrs["style"]))
                found.append({**style, "title": block.all_text()})
            days[column.attrs["data-date"]] = found
    return labels, days


async def test_week_blocks_sit_on_the_hour_of_the_readers_zone(client: AsyncClient, world: World) -> None:
    both = [{"user_id": world.user("participant").id}, {"user_id": world.user("member").id}]
    await meeting(client, world, participants=both)

    labels, days = _week_blocks(
        (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    )
    assert labels[0] == "10 AM"  # English keeps a 12-hour clock in the gutter
    (block,) = days["2026-12-03"]
    # Half-hour rows from the first hour shown: 10:00 is row 1, 45 minutes take two rows.
    assert (block["row"], block["rows"], block["lanes"]) == ("1", "2", "1")
    assert "Weekly sync" in block["title"] and "10:00" in block["title"]

    labels, days = _week_blocks((await page(client, world.user("member"), "/calendar/?view=week&date=2026-12-03")).text)
    assert labels[0] == "3 AM"
    (block,) = days["2026-12-03"]
    assert (block["row"], block["rows"]) == ("1", "2") and "03:00" in block["title"]


async def test_two_overlapping_meetings_share_the_column(client: AsyncClient, world: World) -> None:
    await meeting(client, world)
    await meeting(client, world, title="Design review", starts_at="2026-12-03T10:30:00", ends_at="2026-12-03T11:30:00")
    _labels, days = _week_blocks(
        (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    )
    blocks = sorted(days["2026-12-03"], key=lambda b: b["lane"])
    assert [b["lanes"] for b in blocks] == ["2", "2"] and [b["lane"] for b in blocks] == ["0", "1"]
    assert "Weekly sync" in blocks[0]["title"] and "Design review" in blocks[1]["title"]
    assert [b["row"] for b in blocks] == ["1", "2"]


async def test_the_agenda_page_lists_meetings_with_start_and_end(client: AsyncClient, world: World) -> None:
    made = await meeting(client, world)
    resp = await page(client, world.user("participant"), "/calendar/?date=2026-12-02")
    assert resp.status_code == 200, resp.text
    tree = parse(resp.text)
    item = next(node for node in tree.find_all(data_testid="cal-item") if node.attrs.get("data-ref") == made["ref"])
    assert item.attrs["data-kind"] == "meeting"
    text = item.all_text()
    assert "Weekly sync" in text and "10:00" in text and "10:45" in text


def _block_nodes(html: str, day: str) -> list:
    tree = parse(html)
    column = next(
        node for node in tree.find_all(data_testid="cal-hours")[0].iter() if node.attrs.get("data-date") == day
    )
    return column.find_all(data_testid="cal-block")


async def test_a_block_gives_its_start_end_and_kind(client: AsyncClient, world: World) -> None:
    await meeting(client, world)
    html = (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    (block,) = _block_nodes(html, "2026-12-03")
    assert "sp-cal-block-short" not in block.attrs["class"]
    link = next(node for node in block.iter() if node.tag == "a")
    assert link.attrs["title"] == "Meeting: Weekly sync"
    times = [node.attrs["datetime"] for node in block.iter() if node.tag == "time"]
    assert times == ["2026-12-03T03:00:00+00:00", "2026-12-03T03:45:00+00:00"]
    text = " ".join(block.all_text().split())
    # Shown "10:00–10:45" (the text nodes joined by spaces here); read "10:00 until 10:45, Meeting: Weekly sync".
    assert "10:00 – 10:45" in text and "until 10:45" in text and "Weekly sync" in text


async def test_a_half_hour_meeting_is_a_one_line_block(client: AsyncClient, world: World) -> None:
    await meeting(client, world, title="Stand-up", starts_at="2026-12-03T09:00:00", ends_at="2026-12-03T09:30:00")
    html = (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    (block,) = _block_nodes(html, "2026-12-03")
    assert "sp-cal-block-short" in block.attrs["class"] and "--sp-cal-rows: 1" in block.attrs["style"]
    assert "until 09:30" in block.all_text()


async def test_more_than_three_overlapping_meetings_show_three_and_a_plus_n(client: AsyncClient, world: World) -> None:
    for n in range(5):
        await meeting(client, world, title=f"Parallel session {n}")
    html = (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    blocks = _block_nodes(html, "2026-12-03")
    assert len(blocks) == 3
    assert all("--sp-cal-lanes: 3" in block.attrs["style"] for block in blocks)
    tree = parse(html)
    (more,) = tree.find_all(data_testid="cal-hours-more")
    link = next(node for node in more.iter() if node.tag == "a")
    # The name starts with the visible "+2" (label in name); the rest is for screen readers.
    assert link.text == ["+2"] and link.all_text().startswith("+2 more items at this time: ")
    assert "aria-label" not in link.attrs and link.attrs["aria-haspopup"] == "dialog"
    assert "date=2026-12-03" in link.attrs["href"] and link.attrs["href"].endswith("#sp-cal-dayl")
    assert link.attrs["data-sp-cal-more"] == "2026-12-03"


async def test_hour_labels_in_thai_are_24_hour(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    world.user("participant").language = "th"
    await db_session.commit()
    await meeting(client, world)
    labels, days = _week_blocks(
        (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    )
    assert labels == ["10"]
    (block,) = days["2026-12-03"]
    assert "10:00" in block["title"]


async def test_month_shows_a_meeting_begun_before_the_grid_on_its_first_day(client: AsyncClient, world: World) -> None:
    # The December grid starts on Sunday 29 Nov (English weeks); 23:00 on 28 Nov to 01:00 in Bangkok runs into it.
    made = await meeting(
        client, world, title="Overnight release", starts_at="2026-11-28T23:00:00", ends_at="2026-11-29T01:00:00"
    )
    resp = await page(client, world.user("participant"), "/calendar/?view=month&date=2026-12-03")
    assert resp.status_code == 200, resp.text
    assert bar_refs(cells(resp.text)["2026-11-29"]) == [made["ref"]]


async def test_a_week_days_heading_opens_its_list_when_it_has_items(client: AsyncClient, world: World) -> None:
    await meeting(client, world)
    html = (await page(client, world.user("participant"), "/calendar/?view=week&date=2026-12-03")).text
    grid = cells(html)
    (link,) = grid["2026-12-03"].find_all(data_testid="cal-wcol-link")
    assert link.attrs["data-sp-cal-more"] == "2026-12-03" and link.attrs["href"].endswith("#sp-cal-dayl")
    text = link.all_text()
    assert text.startswith("Thu 3 : ") and "December 3, 2026" in text and "1 item" in text  # the visible text first
    assert grid["2026-12-04"].find_all(data_testid="cal-wcol-link") == []


async def test_the_month_first_days_popover_asks_its_week(client: AsyncClient, world: World) -> None:
    made = await meeting(
        client, world, title="Overnight release", starts_at="2026-11-28T23:00:00", ends_at="2026-11-29T01:00:00"
    )
    grid = cells((await page(client, world.user("participant"), "/calendar/?view=month&date=2026-12-03")).text)
    first = grid["2026-11-29"]
    assert "view=week" in first.attrs["data-sp-cal-list"] and "date=2026-11-29" in first.attrs["data-sp-cal-list"]
    assert "data-sp-cal-list" not in grid["2026-11-30"].attrs
    # That week answers the day's list with the meeting that runs into it.
    popover = {"HX-Request": "true", "HX-Target": "sp-cal-pop-body"}
    resp = await page(client, world.user("participant"), first.attrs["data-sp-cal-list"], headers=popover)
    assert resp.status_code == 200, resp.text
    (listed,) = parse(resp.text).find_all(data_testid="cal-daylist")
    assert listed.attrs["data-date"] == "2026-11-29"
    assert [node.attrs.get("data-ref") for node in listed.find_all(data_testid="cal-item")] == [made["ref"]]
