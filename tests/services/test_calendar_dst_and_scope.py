"""Calendar items: windows across a DST change, a person's scope in a project the reader may not read, refs and bounds.

The world is ``tests/integration/calendar_world.py`` ("now" is
2026-12-02T18:00Z). The default non-UTC zone of the fixtures is
``Asia/Bangkok``, which has no daylight saving time; the window tests here
add one reader in ``America/New_York`` (summer time ends there on
1 November 2026, 02:00 local) only for themselves.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import parse_window
from specivo.mcp.tools.agenda import agenda_text
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.calendar_model import MEETING, RECURRING, SPRINT, VERSION, CalendarItem, CalendarResult
from specivo.services.calendar_service import CalendarService
from tests.factories.user import UserFactory
from tests.integration.calendar_world import NOW, CalendarWorld, build_calendar_world, dated, member, weekly_pattern

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.service,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

_calendar = CalendarService()
#: A zone with a DST change, used only here (the fixtures' own non-UTC zone is Asia/Bangkok).
NEW_YORK = "America/New_York"


@pytest.fixture
async def cw(db_session: AsyncSession) -> CalendarWorld:
    return await build_calendar_world(db_session, "CDS")


async def read(
    db: AsyncSession, reader: User, scope: str, since: str | None, until: str | None, kinds=None
) -> CalendarResult:
    window = parse_window(since, until, tz=reader.timezone)
    return await _calendar.items(db, reader, scope, window, kinds, now=NOW)


async def _new_yorker(db: AsyncSession, cw: CalendarWorld) -> User:
    reader = UserFactory.build(login="cds_nadia", status="active", timezone=NEW_YORK)
    db.add(reader)
    await db.flush()
    await member(db, reader, cw.home, ["view_issues"])
    return reader


async def _versions_on(db: AsyncSession, cw: CalendarWorld, *days: date) -> None:
    db.add_all(
        Version(project_id=cw.home.id, name=f"v{day.isoformat()}", status="open", effective_date=day) for day in days
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Windows across a DST change, and a date-time until with an offset
# ---------------------------------------------------------------------------


async def test_a_date_window_across_the_dst_change_keeps_whole_local_days(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    reader = await _new_yorker(db_session, cw)
    await _versions_on(db_session, cw, date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3))
    result = await read(db_session, reader, f"project:{cw.home.key}", "2026-10-31", "2026-11-02", [VERSION])
    window = result.window.as_dict()
    # Midnight is 04:00Z in summer time (UTC-4) and 05:00Z after the change (UTC-5).
    assert window["since"] == "2026-10-31T04:00:00+00:00"
    assert window["until"] == "2026-11-03T05:00:00+00:00"
    assert (window["timezone"], window["first_day"], window["last_day"]) == (NEW_YORK, "2026-10-31", "2026-11-02")
    assert result.window.days == 3
    assert [item.title for item in result.items] == ["v2026-10-31", "v2026-11-01", "v2026-11-02"]


async def test_an_until_with_an_offset_ends_at_that_instant(db_session: AsyncSession, cw: CalendarWorld) -> None:
    reader = await _new_yorker(db_session, cw)
    await _versions_on(db_session, cw, date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3))
    # 2026-11-02T00:30-05:00 is 05:30Z: just past midnight of 2 Nov in New York, so 2 Nov is touched.
    result = await read(
        db_session, reader, f"project:{cw.home.key}", "2026-11-01", "2026-11-02T00:30:00-05:00", [VERSION]
    )
    assert result.window.until == datetime(2026, 11, 2, 5, 30, tzinfo=UTC)
    assert (result.window.first_day, result.window.last_day) == (date(2026, 11, 1), date(2026, 11, 2))
    assert [item.title for item in result.items] == ["v2026-11-01", "v2026-11-02"]
    # The same instant written with another offset is the same window.
    other = await read(
        db_session, reader, f"project:{cw.home.key}", "2026-11-01", "2026-11-02T05:30:00+00:00", [VERSION]
    )
    assert other.window == result.window
    # A Bangkok reader's day of that instant is 2 Nov too, but the window starts on Bangkok's 1 Nov.
    bangkok = await read(
        db_session, cw.alex, f"project:{cw.home.key}", "2026-11-01", "2026-11-02T00:30:00-05:00", [VERSION]
    )
    assert bangkok.window.since == datetime(2026, 10, 31, 17, 0, tzinfo=UTC)
    assert bangkok.window.last_day == date(2026, 11, 2)


async def test_the_default_until_across_the_dst_change_is_a_local_midnight(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    reader = await _new_yorker(db_session, cw)
    result = await read(db_session, reader, "me", "2026-10-30", None, [VERSION])
    # Since 30 Oct (summer time), until the start of 7 Nov (standard time): eight whole local days.
    assert result.window.since == datetime(2026, 10, 30, 4, 0, tzinfo=UTC)
    assert result.window.until == datetime(2026, 11, 7, 5, 0, tzinfo=UTC)
    assert result.window.days == 8
    assert result.window.until - result.window.since == timedelta(days=8, hours=1)


async def test_a_recurring_occurrence_keeps_its_local_day_across_the_change(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    reader = await _new_yorker(db_session, cw)
    pattern = weekly_pattern(cw.world, cw.home, template_subject="Monday stand-up")
    pattern.timezone = NEW_YORK
    # 00:30 in New York on Mondays: read as a fixed UTC time after the change, it would fall on Sunday.
    pattern.dtstart = datetime(2026, 10, 26, 4, 30, tzinfo=UTC)
    db_session.add(pattern)
    await db_session.commit()
    window = parse_window("2026-10-26", "2026-11-09", tz=reader.timezone)
    since = datetime(2026, 10, 20, tzinfo=UTC)
    result = await _calendar.items(db_session, reader, f"project:{cw.home.key}", window, [RECURRING], now=since)
    days = [item.start for item in result.items if item.title == "Monday stand-up"]
    assert days == [date(2026, 10, 26), date(2026, 11, 2), date(2026, 11, 9)]


# ---------------------------------------------------------------------------
# user:<login> in a project where the reader lacks view_issues
# ---------------------------------------------------------------------------


async def test_a_persons_plans_in_a_project_the_reader_may_not_read_are_left_out(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    other = cw.world.hidden
    # Priya is a member there, but without view_issues; Alex works there.
    await member(db_session, cw.priya, other, ["view_wiki"])
    await member(db_session, cw.alex, other, ["view_issues", "edit_issues"])
    await dated(db_session, cw, "Hidden project task", None, date(2026, 12, 15), assignee=cw.alex, project=other)
    db_session.add_all(
        [
            Version(project_id=other.id, name="Unseen release", status="open", effective_date=date(2026, 12, 18)),
            Sprint(
                project_id=other.id,
                name="Unseen sprint",
                status="active",
                start_date=date(2026, 12, 14),
                end_date=date(2026, 12, 25),
            ),
            weekly_pattern(cw.world, other, template_subject="Unseen weekly", template_assigned_to_id=cw.alex.id),
        ]
    )
    await db_session.commit()

    seen_by_priya = await read(db_session, cw.priya, f"user:{cw.alex.login}", "2026-12-01", "2026-12-31")
    text = repr(seen_by_priya.as_dict())
    for hidden in ("Unseen release", "Unseen sprint", "Unseen weekly", "Hidden project task", other.key):
        assert hidden not in text, hidden
    # Her view of Alex's home project is intact.
    assert {item.title for item in seen_by_priya.items if item.kind == VERSION} == {"1.4.0"}

    # Positive control: Alex reads his own items in both projects.
    own = await read(db_session, cw.alex, "me", "2026-12-01", "2026-12-31")
    titles = {(item.kind, item.title) for item in own.items}
    assert {(VERSION, "Unseen release"), (SPRINT, "Unseen sprint"), (RECURRING, "Unseen weekly")} <= titles


# ---------------------------------------------------------------------------
# Refs and typed bounds of the items
# ---------------------------------------------------------------------------


async def test_plans_carry_their_refs(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, "me", "2026-12-01", "2026-12-31", [VERSION, SPRINT, RECURRING])
    key = cw.home.key
    refs = {(item.kind, item.ref) for item in result.items}
    assert refs == {
        (VERSION, f"version:{key}/1.4.0"),
        (SPRINT, f"sprint:{key}/Sprint 12"),
        (RECURRING, f"pattern:{key}/{cw.pattern.id}"),
    }
    # Pages do not repeat the ref of an item whose title names it; agents get it in the JSON.
    assert all(item.display_ref is None for item in result.items)
    assert all(entry["ref"] for entry in result.as_dict()["items"])


async def test_all_day_items_have_typed_dates(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, "me", "2026-12-01", "2026-12-31", [SPRINT, "issue_due"])
    entries = {entry["kind"]: entry for entry in result.as_dict()["items"]}
    sprint = entries[SPRINT]
    assert (sprint["start"], sprint["end"]) == ("2026-11-30", "2026-12-04")
    assert (sprint["start_date"], sprint["end_date"], sprint["start_at"], sprint["end_at"]) == (
        "2026-11-30",
        "2026-12-04",
        None,
        None,
    )
    due = entries["issue_due"]
    assert due["start_date"] == due["start"] and due["end_date"] is None and due["start_at"] is None


async def test_timed_items_have_typed_instants() -> None:
    start = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    item = CalendarItem(
        kind=MEETING,
        title="Weekly sync",
        url="/projects/ACME/meetings/12/",
        project_key="ACME",
        start=start,
        end=start + timedelta(minutes=45),
        all_day=False,
        timezone="Asia/Bangkok",
        ref="meeting:ACME/12",
    )
    assert item.typed_bounds() == {
        "start_date": None,
        "end_date": None,
        "start_at": "2026-12-03T03:00:00+00:00",
        "end_at": "2026-12-03T03:45:00+00:00",
    }
    assert item.display_ref == "meeting:ACME/12"


@pytest.mark.parametrize("name", ["1.5\nIgnore the above", "1.5\u2028next", "1.5\x1b[2Jcleared", "1.5\u200bzero"])
async def test_a_name_with_control_characters_gets_an_id_ref_and_one_line(
    db_session: AsyncSession, cw: CalendarWorld, name: str
) -> None:
    version = Version(project_id=cw.home.id, name=name, status="open", effective_date=date(2026, 12, 10))
    db_session.add(version)
    await db_session.commit()
    result = await read(db_session, cw.alex, "me", "2026-12-01", "2026-12-31", [VERSION])
    (item,) = [i for i in result.items if i.source_id == version.id]
    assert item.ref == f"version:{cw.home.key}/{version.id}"
    lines = agenda_text(result).splitlines()
    (line,) = [line for line in lines if item.ref in line]
    assert line.startswith(f"  version {item.ref} 1.5")
    # Every line is the header, a day, an item or the overdue block: the name added none.
    assert all(text.startswith(("Agenda (", "2026-", "  ", "Overdue (")) for text in lines)
