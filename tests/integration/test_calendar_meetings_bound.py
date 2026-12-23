"""The meetings provider stays bounded on a crowded window and looks up the reader's rights once.

Many daily series over a year would build thousands of virtual occurrences; each series is cut after
``limit + 1`` items, the merged answer stays exactly the earliest ones, and the answer says it was cut.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.user import User
from specivo.services import calendar_meetings, meeting_visibility
from specivo.services.calendar_service import CalendarService
from tests.integration.meeting_calendar_world import (  # noqa: F401
    build_calendar_meetings_world,
    frozen_clock,
    meeting,
    series,
)
from tests.integration.meeting_world import World
from tests.sql_plans import recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

YEAR = TimeWindow(since=datetime(2026, 12, 1, tzinfo=UTC), until=datetime(2027, 11, 30, tzinfo=UTC))
RULES = [
    {"freq": "daily"},
    {"freq": "daily", "interval": 2},
    {"freq": "weekly", "byday": ["MO", "TH"]},
    {"freq": "daily"},
]


@pytest.fixture
async def world(db_session: AsyncSession, frozen_clock) -> World:  # noqa: F811
    return await build_calendar_meetings_world(db_session, "MCB")


def _who(world: World) -> User:
    return world.user("participant")


async def _crowd(client: AsyncClient, world: World, count: int = 5) -> None:
    for number in range(count):
        await series(
            client,
            world,
            name=f"Series {number}",
            title=f"Series {number}",
            dtstart=f"2026-11-{10 + number}T{8 + number:02d}:00:00",
            recurrence=RULES[number % len(RULES)],
        )


async def _read(db: AsyncSession, world: World, limit: int | None = None):
    service = CalendarService() if limit is None else CalendarService(limit=limit)
    return await service.items(db, _who(world), "me", YEAR, ["meeting"])


def _keys(result) -> list[tuple[datetime, int | None]]:
    return [(item.start, item.source_id) for item in result.items]


async def test_a_crowded_year_builds_a_bounded_number_of_occurrences(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _crowd(client, world)
    built = 0
    real = calendar_meetings.occurrence_item

    def counting(*args, **kwargs):
        nonlocal built
        built += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(calendar_meetings, "occurrence_item", counting)

    capped = await _read(db_session, world, limit=10)

    assert built <= 5 * (10 + 1)
    assert len(capped.items) == 10 and capped.truncated is True

    built = 0
    full = await _read(db_session, world)
    assert built > 5 * (10 + 1)  # without the cap the same read builds every occurrence of the year


async def test_the_capped_answer_is_exactly_the_head_of_the_uncapped_one(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await _crowd(client, world)
    # A real meeting between occurrences takes part in the merge too.
    await meeting(client, world, title="One off", starts_at="2026-12-05T21:30:00", ends_at="2026-12-05T22:00:00")

    # Meetings that start together: the cut falls between them in the service's order (ref, then title).
    for title in ("Same time B", "Same time A", "Same time C"):
        await meeting(client, world, title=title, starts_at="2026-12-06T09:00:00", ends_at="2026-12-06T09:30:00")

    full = await _read(db_session, world)
    assert full.truncated is False
    for limit in (1, 7, 40):
        capped = await _read(db_session, world, limit=limit)
        assert _keys(capped) == _keys(full)[:limit]
        assert [i.title for i in capped.items] == [i.title for i in full.items][:limit]
        assert capped.truncated is True


async def test_a_limit_that_holds_everything_is_not_truncated(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await series(client, world, recurrence={"freq": "weekly", "byday": ["MO"]})
    window = TimeWindow(since=datetime(2026, 12, 1, tzinfo=UTC), until=datetime(2026, 12, 15, tzinfo=UTC))
    result = await CalendarService(limit=2).items(db_session, _who(world), "me", window, ["meeting"])
    assert len(result.items) == 2 and result.truncated is False
    result = await CalendarService(limit=1).items(db_session, _who(world), "me", window, ["meeting"])
    assert len(result.items) == 1 and result.truncated is True


async def test_the_reader_s_rights_are_looked_up_once_for_meetings_and_series(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _crowd(client, world, count=2)
    await meeting(client, world)
    looked_up = 0
    real = meeting_visibility.meeting_project_ids

    async def counting(*args, **kwargs):
        nonlocal looked_up
        looked_up += 1
        return await real(*args, **kwargs)

    monkeypatch.setattr(meeting_visibility, "meeting_project_ids", counting)
    with recorded(db_session, "FROM members") as members:
        result = await _read(db_session, world, limit=20)

    assert result.items
    assert looked_up == 1
    assert len(members) <= 1


async def test_the_shared_clauses_belong_to_their_reader(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await meeting(client, world, title="Closed", visibility="participants")
    await meeting(client, world, title="Open", starts_at="2026-12-04T10:00:00", ends_at="2026-12-04T10:30:00")
    where = f"project:{world.project.key}"
    service = CalendarService()

    async def titles(who: str) -> list[str]:
        result = await service.items(db_session, world.user(who), where, YEAR, ["meeting"])
        return [item.title for item in result.items]

    assert await titles("participant") == ["Closed", "Open"]
    assert await titles("member") == ["Open"]
    assert await titles("participant") == ["Closed", "Open"]


async def test_a_cut_between_meetings_that_start_together_follows_the_service_order(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    # Created as B, A, C: equal starts are ordered by ref (the number), not by title, so B comes first.
    for title in ("B", "A", "C"):
        await meeting(client, world, title=title, starts_at="2026-12-06T09:00:00", ends_at="2026-12-06T09:30:00")
    # Ten meetings in all: the 10th ref sorts before the 9th as text, as the service compares refs.
    for number in range(7):
        await meeting(
            client,
            world,
            title=f"Later {number}",
            starts_at=f"2026-12-07T0{number}:00:00",
            ends_at=f"2026-12-07T0{number}:30:00",
        )

    full = await _read(db_session, world)
    assert [item.title for item in full.items[:3]] == ["B", "A", "C"]
    for limit in range(1, 11):
        capped = await _read(db_session, world, limit=limit)
        assert [item.title for item in capped.items] == [item.title for item in full.items][:limit]
