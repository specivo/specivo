"""Calendar items against the database: kinds, scopes, markers, recurring occurrences, visibility, limits.

The world is ``tests/integration/calendar_world.py``; "now" is fixed at
2026-12-02T18:00Z (3 Dec in Bangkok, 2 Dec in UTC). Visibility runs with two
non-admin members, and hidden things are checked to be absent from the whole
JSON and text of the answer, by key and by title.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.time_window import parse_window
from specivo.mcp.tools.agenda import agenda_text
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.calendar_model import (
    DUE_AFTER_SPRINT,
    DUE_AFTER_VERSION,
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    MAX_ITEMS,
    OVERDUE,
    RECURRING,
    SPRINT,
    STARTS_BEFORE_PREDECESSOR_ENDS,
    VERSION,
    VERSION_OVERDUE,
    CalendarItem,
    CalendarResult,
)
from specivo.services.calendar_service import CalendarService
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.calendar_world import (
    HIDDEN_PRED,
    NOW,
    SECRET,
    SECRET_PATTERN,
    CalendarWorld,
    build_calendar_world,
    dec,
    weekly_pattern,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.service,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

_calendar = CalendarService()


@pytest.fixture
async def cw(db_session: AsyncSession) -> CalendarWorld:
    return await build_calendar_world(db_session, "CLS")


async def read(
    db: AsyncSession, reader, scope: str = "me", since: str = "2026-12-01", until: str = "2026-12-31", kinds=None
) -> CalendarResult:
    window = parse_window(since, until, tz=reader.timezone)
    return await _calendar.items(db, reader, scope, window, kinds, now=NOW)


def find(result: CalendarResult, kind: str, ref: str | None = None, title: str | None = None) -> list[CalendarItem]:
    return [
        item
        for item in result.items
        if item.kind == kind and (ref is None or item.ref == ref) and (title is None or item.title == title)
    ]


def codes(item: CalendarItem) -> set[str]:
    return {marker.code for marker in item.markers}


def everything(result: CalendarResult) -> str:
    return json.dumps(result.as_dict()) + "\n" + agenda_text(result)


# ---------------------------------------------------------------------------
# Scope me: each kind, each once
# ---------------------------------------------------------------------------


async def test_me_lists_my_issues_plans_and_occurrences_each_once(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)

    due = {item.ref: item.start for item in result.items if item.kind == ISSUE_DUE}
    assert due == {
        cw.key("late_for_version"): dec(5),
        cw.key("on_version_date"): dec(1),
        cw.key("span"): dec(9),
        cw.key("private"): dec(4),
        cw.key("closed"): dec(4),
        cw.key("successor"): dec(8),
        cw.key("late_for_sprint"): dec(6),
        cw.key("generated"): dec(21),
    }
    starts = {item.ref: item.start for item in result.items if item.kind == ISSUE_START}
    assert starts == {cw.key("span"): dec(4), cw.key("successor"): dec(5)}
    assert not find(result, ISSUE_SPAN)  # opt-in only
    assert [(i.title, i.start) for i in find(result, VERSION)] == [("1.4.0", dec(1))]
    assert [(i.title, i.start, i.end) for i in find(result, SPRINT)] == [("Sprint 12", date(2026, 11, 30), dec(4))]
    # Priya's issues are not Alex's agenda.
    assert cw.key("due_dec_2") not in due
    keys = [(item.kind, item.ref, item.start, item.title) for item in result.items]
    assert len(keys) == len(set(keys))


async def test_items_are_in_day_order(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    days = [item.listed_on(result.window) for item in result.items]
    assert days == sorted(days)
    # A sprint that began before the window is listed on the window's first day.
    assert find(result, SPRINT)[0].listed_on(result.window) == dec(1)


async def test_issue_span_is_one_item_from_start_to_due(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, kinds=["issue_span"])
    spans = {item.ref: (item.start, item.end) for item in result.items}
    assert spans == {cw.key("span"): (dec(4), dec(9)), cw.key("successor"): (dec(5), dec(8))}


async def test_kinds_narrow_the_answer(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, kinds="version,sprint")
    assert {item.kind for item in result.items} == {VERSION, SPRINT}
    assert result.overdue == []  # the overdue block belongs to issue_due


# ---------------------------------------------------------------------------
# Markers
# ---------------------------------------------------------------------------


async def test_due_after_version_is_at_risk_and_names_the_version(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    late = find(result, ISSUE_DUE, cw.key("late_for_version"))[0]
    assert codes(late) == {DUE_AFTER_VERSION}
    assert late.at_risk
    assert "!due_after_version(1.4.0: 2026-12-01)" in agenda_text(result)


async def test_due_on_the_version_date_is_not_at_risk(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    on_date = find(result, ISSUE_DUE, cw.key("on_version_date"))[0]
    assert DUE_AFTER_VERSION not in codes(on_date)
    assert codes(on_date) == {OVERDUE}  # 1 Dec is before Alex's today (3 Dec)
    assert not on_date.at_risk


async def test_due_after_sprint(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    item = find(result, ISSUE_DUE, cw.key("late_for_sprint"))[0]
    assert codes(item) == {DUE_AFTER_SPRINT}
    assert item.markers[0].name == "Sprint 12"
    assert item.markers[0].on == dec(4)


async def test_broken_precedes_marks_the_successor(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    for item in find(result, ISSUE_DUE, cw.key("successor")) + find(result, ISSUE_START, cw.key("successor")):
        assert codes(item) == {STARTS_BEFORE_PREDECESSOR_ENDS}
        assert item.markers[0].ref == cw.key("predecessor")
        assert item.markers[0].on == dec(6)


async def test_a_hidden_predecessor_sets_no_marker(db_session: AsyncSession, cw: CalendarWorld) -> None:
    for reader in (cw.priya, cw.alex):
        result = await read(db_session, reader, scope=f"project:{cw.home.key}")
        item = find(result, ISSUE_START, cw.key("after_hidden"))[0]
        assert codes(item) == set()
        assert cw.key("hidden_pred") not in everything(result)
        assert HIDDEN_PRED not in everything(result)
    # The admin sees the predecessor, so the constraint is reported.
    result = await read(db_session, cw.world.admin, scope=f"project:{cw.home.key}")
    item = find(result, ISSUE_START, cw.key("after_hidden"))[0]
    assert [m.ref for m in item.markers] == [cw.key("hidden_pred")]


async def test_closed_issues_in_the_window_have_no_markers(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    closed = find(result, ISSUE_DUE, cw.key("closed"))[0]
    assert closed.closed
    assert closed.markers == ()


async def test_version_overdue(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    assert codes(find(result, VERSION)[0]) == {VERSION_OVERDUE}


async def test_version_overdue_counts_only_open_issues_the_reader_sees(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    # Leave only a private issue on the version: Priya cannot see it, so the version is not overdue for her.
    for name in ("late_for_version", "on_version_date"):
        cw.issues[name].fixed_version_id = None
    cw.issues["private"].fixed_version_id = cw.version.id
    await db_session.commit()
    priya = await read(db_session, cw.priya, scope=f"project:{cw.home.key}", kinds=["version"])
    alex = await read(db_session, cw.alex, scope=f"project:{cw.home.key}", kinds=["version"])
    assert codes(priya.items[0]) == set()
    assert codes(alex.items[0]) == {VERSION_OVERDUE}


async def test_overdue_block_lists_open_issues_due_before_the_window(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    result = await read(db_session, cw.alex, since="2026-12-03")
    assert [item.ref for item in result.overdue] == [cw.key("long_overdue"), cw.key("on_version_date")]
    assert all(OVERDUE in codes(item) for item in result.overdue)
    assert cw.key("closed") not in [item.ref for item in result.overdue]


# ---------------------------------------------------------------------------
# Today in the reader's time zone
# ---------------------------------------------------------------------------


async def test_due_on_the_second_is_overdue_in_bangkok_but_not_in_utc(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    scope = f"project:{cw.home.key}"
    bangkok = await read(db_session, cw.alex, scope=scope)
    utc = await read(db_session, cw.priya, scope=scope)
    assert bangkok.window.today == dec(3)
    assert utc.window.today == dec(2)
    assert codes(find(bangkok, ISSUE_DUE, cw.key("due_dec_2"))[0]) == {OVERDUE}
    assert codes(find(utc, ISSUE_DUE, cw.key("due_dec_2"))[0]) == set()


async def test_default_window_is_today_and_the_next_seven_days(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await _calendar.items(db_session, cw.alex, now=NOW)
    assert (result.window.first_day, result.window.last_day) == (dec(3), dec(10))
    result = await _calendar.items(db_session, cw.priya, now=NOW)
    assert (result.window.first_day, result.window.last_day) == (dec(2), dec(9))


# ---------------------------------------------------------------------------
# Recurring patterns
# ---------------------------------------------------------------------------


async def test_occurrences_skip_the_skipped_and_the_generated(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex)
    occurrences = [item.start for item in find(result, RECURRING)]
    # Mondays in Bangkok (06:00 there is 23:00 UTC the day before): 14 Dec skipped, 21 Dec generated.
    assert occurrences == [dec(7), dec(28)]
    assert {item.timezone for item in find(result, RECURRING)} == {"Asia/Bangkok"}
    generated = [item for item in result.items if item.start == dec(21)]
    assert [(item.kind, item.ref) for item in generated] == [(ISSUE_DUE, cw.key("generated"))]


async def test_an_occurrence_whose_issue_is_hidden_shows_as_not_generated(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    """Priya may not see the private generated issue: its occurrence stays a recurring item, no gap betrays it."""
    cw.issues["generated"].is_private = True
    await db_session.commit()
    scope = f"project:{cw.home.key}"
    hidden = await read(db_session, cw.priya, scope=scope, kinds=["recurring"])
    assert dec(21) in [item.start for item in find(hidden, RECURRING)]
    seen = await read(db_session, cw.alex, scope=scope, kinds=["recurring"])
    assert dec(21) not in [item.start for item in find(seen, RECURRING)]


async def test_occurrences_before_now_are_not_listed(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, since="2026-11-01", until="2026-12-06")
    assert find(result, RECURRING) == []  # 30 Nov is past; 7 Dec is outside


async def test_a_private_pattern_is_seen_only_by_who_would_see_its_issues(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    scope = f"project:{cw.home.key}"
    for reader in (cw.alex, cw.priya):
        result = await read(db_session, reader, scope=scope)
        assert SECRET_PATTERN not in everything(result)
    admin = await read(db_session, cw.world.admin, scope=scope)
    assert find(admin, RECURRING, title=SECRET_PATTERN)


async def test_a_private_pattern_assigned_to_the_reader_is_theirs(db_session: AsyncSession, cw: CalendarWorld) -> None:
    cw.private_pattern.template_assigned_to_id = cw.priya.id
    await db_session.commit()
    result = await read(db_session, cw.priya)
    assert find(result, RECURRING, title=SECRET_PATTERN)
    assert SECRET_PATTERN not in everything(await read(db_session, cw.alex, scope=f"project:{cw.home.key}"))


# ---------------------------------------------------------------------------
# Scopes and visibility
# ---------------------------------------------------------------------------


async def test_private_issue_only_for_who_may_see_it(db_session: AsyncSession, cw: CalendarWorld) -> None:
    scope = f"project:{cw.home.key}"
    alex = await read(db_session, cw.alex, scope=scope)
    assert find(alex, ISSUE_DUE, cw.key("private"))
    for result in (
        await read(db_session, cw.priya, scope=scope),
        await read(db_session, cw.priya, scope=f"user:{cw.alex.login}"),
    ):
        assert cw.key("private") not in everything(result)
        assert SECRET not in everything(result)


async def test_user_scope_reads_the_persons_items_as_the_reader_sees_them(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    result = await read(db_session, cw.priya, scope=f"user:{cw.alex.login}")
    refs = {item.ref for item in result.items if item.ref}
    assert cw.key("late_for_version") in refs
    assert cw.key("due_dec_2") not in refs  # Priya's own, not Alex's
    assert find(result, RECURRING)  # Alex's weekly report, visible to Priya
    assert result.window.today == dec(2)  # the reader's today, not Alex's


async def test_project_scope_reads_everything_the_reader_may_see(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.priya, scope=f"project:{cw.home.key}")
    refs = {item.ref for item in result.items if item.ref}
    assert {cw.key("due_dec_2"), cw.key("late_for_version"), cw.key("predecessor")} <= refs


async def test_unknown_and_hidden_project_answer_the_same(db_session: AsyncSession, cw: CalendarWorld) -> None:
    hidden_key = cw.world.hidden.key
    with pytest.raises(NotFoundError) as hidden:
        await read(db_session, cw.priya, scope=f"project:{hidden_key}")
    with pytest.raises(NotFoundError) as unknown:
        await read(db_session, cw.priya, scope="project:CLSZZ")
    assert hidden.value.message.replace(hidden_key, "?") == unknown.value.message.replace("CLSZZ", "?")


async def test_unknown_and_hidden_user_answer_the_same(db_session: AsyncSession, cw: CalendarWorld) -> None:
    with pytest.raises(NotFoundError) as hidden:
        await read(db_session, cw.priya, scope=f"user:{cw.omar.login}")
    with pytest.raises(NotFoundError) as unknown:
        await read(db_session, cw.priya, scope="user:cls_nobody")
    assert hidden.value.message.replace(cw.omar.login, "?") == unknown.value.message.replace("cls_nobody", "?")
    # Alex's role lists every user, so Omar is found for him (and holds nothing Alex may see).
    result = await read(db_session, cw.alex, scope=f"user:{cw.omar.login}")
    assert result.items == []


async def test_module_off_hides_the_projects_kinds(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == cw.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    project = await read(db_session, cw.alex, scope=f"project:{cw.home.key}")
    mine = await read(db_session, cw.alex)
    assert project.items == [] and project.overdue == []
    assert mine.items == [] and mine.overdue == []


async def test_project_limited_key_reads_only_its_projects(db_session: AsyncSession, cw: CalendarWorld) -> None:
    with bound_scope(ProjectScope(frozenset({cw.world.hidden.id}))):
        mine = await read(db_session, cw.alex)
        assert mine.items == [] and mine.overdue == []
        with pytest.raises(NotFoundError):
            await read(db_session, cw.alex, scope=f"project:{cw.home.key}")
    with bound_scope(ProjectScope(frozenset({cw.home.id}))):
        assert (await read(db_session, cw.alex)).items


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("since", "until", "field"),
    [
        ("2026-01-01", "2027-01-02", "until"),
        ("2026-12-10", "2026-12-01", "until"),
        ("soon", None, "since"),
        ("9999-12-30", None, "since"),
        ("1800-01-01", "1800-01-02", "since"),
    ],
)
async def test_window_errors(
    db_session: AsyncSession, cw: CalendarWorld, since: str, until: str | None, field: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        await read(db_session, cw.alex, since=since, until=until)  # type: ignore[arg-type]
    assert caught.value.field == field


async def test_366_days_is_the_longest_window(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, since="2026-01-01", until="2026-12-31")
    assert result.window.days == 365
    result = await read(db_session, cw.alex, since="2027-12-31", until="2028-12-30")
    assert result.window.days == 366


@pytest.mark.parametrize(("scope", "kinds"), [("project:", None), ("team:x", None), ("me", ["meetings"])])
async def test_scope_and_kind_errors(db_session: AsyncSession, cw: CalendarWorld, scope: str, kinds) -> None:
    with pytest.raises(ValidationError):
        await read(db_session, cw.alex, scope=scope, kinds=kinds)


def _bulk_due(n: int) -> date:
    """Due dates of the bulk issues: spread over 2026, not in the order of their ids."""
    return date(2026, 1 + n % 12, 1 + n % 28)


async def _bulk_issues(
    db: AsyncSession, cw: CalendarWorld, count: int, *, private: bool = False, start: int = 1000
) -> None:
    status_id = cw.issues["span"].status_id
    priority_id = cw.issues["span"].priority_id
    rows = [
        {
            "project_id": cw.home.id,
            "project_key": cw.home.key,
            "sequence_number": start + n,
            "tracker_id": cw.world.tracker_id,
            "status_id": status_id,
            "priority_id": priority_id,
            "author_id": cw.world.admin.id,
            "subject": f"Bulk {n}",
            "due_date": _bulk_due(n),
            "is_private": private,
            "fixed_version_id": cw.version.id,
        }
        for n in range(count)
    ]
    await db.execute(insert(Issue), rows)
    await db.commit()


async def test_more_than_the_cap_is_truncated(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await _bulk_issues(db_session, cw, MAX_ITEMS + 1)
    result = await read(
        db_session,
        cw.priya,
        scope=f"project:{cw.home.key}",
        since="2026-01-01",
        until="2026-12-31",
        kinds=["issue_due"],
    )
    assert len(result.items) == MAX_ITEMS
    assert result.truncated
    # The cut keeps the earliest: no bulk issue due before the last listed day is left out.
    listed = {item.title for item in result.items}
    last = result.items[-1].start
    left_out = [n for n in range(MAX_ITEMS + 1) if _bulk_due(n) < last and f"Bulk {n}" not in listed]
    assert left_out == []


async def test_hidden_issues_do_not_count_towards_the_cap(db_session: AsyncSession, cw: CalendarWorld) -> None:
    # Exactly the cap of visible issues in 2026, plus private ones Priya may not see: not truncated for her.
    visible_in_2026 = len(
        find(
            await read(
                db_session,
                cw.priya,
                scope=f"project:{cw.home.key}",
                since="2026-01-01",
                until="2026-12-31",
                kinds=["issue_due"],
            ),
            ISSUE_DUE,
        )
    )
    await _bulk_issues(db_session, cw, MAX_ITEMS - visible_in_2026, start=1000)
    await _bulk_issues(db_session, cw, 50, private=True, start=5000)
    result = await read(
        db_session,
        cw.priya,
        scope=f"project:{cw.home.key}",
        since="2026-01-01",
        until="2026-12-31",
        kinds=["issue_due"],
    )
    assert len(result.items) == MAX_ITEMS
    assert not result.truncated
    admin = await read(
        db_session,
        cw.world.admin,
        scope=f"project:{cw.home.key}",
        since="2026-01-01",
        until="2026-12-31",
        kinds=["issue_due"],
    )
    assert admin.truncated


async def test_a_year_of_two_thousand_issues_takes_a_bounded_number_of_queries(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    await _bulk_issues(db_session, cw, MAX_ITEMS - 20)
    await read(db_session, cw.priya, scope=f"project:{cw.home.key}", since="2026-01-01", until="2026-12-31")  # warm-up
    with recorded_statements(db_session) as small:
        await read(db_session, cw.priya, scope=f"project:{cw.home.key}", since="2026-12-01", until="2026-12-03")
    with recorded_statements(db_session) as large:
        result = await read(
            db_session, cw.priya, scope=f"project:{cw.home.key}", since="2026-01-01", until="2026-12-31"
        )
    assert len(result.items) > 1900
    assert len(large) <= 40, large
    # Markers on two thousand issues cost no more statements than on a handful.
    assert len(large) <= len(small) + 4, (len(small), len(large))


# ---------------------------------------------------------------------------
# Review follow-ups: same-day issues, recurring windows and cost, accounts
# ---------------------------------------------------------------------------


async def test_an_issue_starting_and_due_the_same_day(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await _bulk_issues(db_session, cw, 1, start=7000)
    await db_session.execute(
        update(Issue)
        .where(Issue.subject == "Bulk 0")
        .values(start_date=dec(10), due_date=dec(10), fixed_version_id=None)
    )
    await db_session.commit()
    scope = f"project:{cw.home.key}"
    every = await read(db_session, cw.priya, scope=scope)
    assert [item.kind for item in every.items if item.title == "Bulk 0"] == [ISSUE_DUE]
    starts = await read(db_session, cw.priya, scope=scope, kinds=["issue_start"])
    assert [item.kind for item in starts.items if item.title == "Bulk 0"] == [ISSUE_START]


async def test_occurrences_over_a_long_window(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await read(db_session, cw.alex, since="2026-12-01", until="2027-06-30", kinds=["recurring"])
    mondays = [dec(7) + timedelta(weeks=n) for n in range(30)]
    expected = [day for day in mondays if day not in (dec(14), dec(21)) and day <= date(2027, 6, 30)]
    assert [item.start for item in find(result, RECURRING)] == expected


async def test_an_occurrence_is_listed_on_its_day_in_the_patterns_zone(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    # Monday 06:00 in Bangkok is Sunday 23:00 UTC: Priya (UTC) still finds it on Monday 7 Dec.
    scope = f"project:{cw.home.key}"
    monday = await read(db_session, cw.priya, scope=scope, since="2026-12-07", until="2026-12-07", kinds=["recurring"])
    assert [item.start for item in find(monday, RECURRING)] == [dec(7)]
    sunday = await read(db_session, cw.priya, scope=scope, since="2026-12-06", until="2026-12-06", kinds=["recurring"])
    assert find(sunday, RECURRING) == []


async def test_recurring_items_take_the_same_queries_for_one_pattern_or_ten(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    scope = f"project:{cw.home.key}"
    await read(db_session, cw.priya, scope=scope, kinds=["recurring"])  # warm-up
    with recorded_statements(db_session) as few:
        await read(db_session, cw.priya, scope=scope, since="2026-12-01", until="2027-11-30", kinds=["recurring"])
    db_session.add_all([weekly_pattern(cw.world, cw.home, template_subject=f"Extra {n}") for n in range(10)])
    await db_session.commit()
    with recorded_statements(db_session) as many:
        result = await read(
            db_session, cw.priya, scope=scope, since="2026-12-01", until="2027-11-30", kinds=["recurring"]
        )
    assert len(find(result, RECURRING)) > 500
    assert len(many) == len(few), (len(few), len(many))


async def test_the_cut_of_recurring_items_keeps_the_earliest(db_session: AsyncSession, cw: CalendarWorld) -> None:
    db_session.add_all([weekly_pattern(cw.world, cw.home, template_subject=f"Extra {n}") for n in range(40)])
    await db_session.commit()
    result = await read(
        db_session,
        cw.priya,
        scope=f"project:{cw.home.key}",
        since="2026-12-01",
        until="2027-11-30",
        kinds=["recurring"],
    )
    assert result.truncated
    # 42 weekly patterns over a year: the 2,000 kept are the first weeks of all of them.
    assert {item.start for item in result.items if item.title == "Extra 39"} >= {dec(7), dec(28)}
    assert result.items[-1].start < date(2027, 11, 30)


async def test_a_locked_account_is_not_found(db_session: AsyncSession, cw: CalendarWorld) -> None:
    login = cw.alex.login
    cw.alex.status = "locked"
    await db_session.commit()
    with pytest.raises(NotFoundError):
        await read(db_session, cw.priya, scope=f"user:{login}")


# ---------------------------------------------------------------------------
# Assignee filter (project scope)
# ---------------------------------------------------------------------------


async def assigned(db: AsyncSession, reader, cw: CalendarWorld, assignee: str) -> CalendarResult:
    window = parse_window("2026-12-01", "2026-12-31", tz=reader.timezone)
    return await _calendar.items(db, reader, f"project:{cw.home.key}", window, None, now=NOW, assignee=assignee)


async def test_assignee_narrows_issues_and_patterns(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await assigned(db_session, cw.priya, cw, cw.alex.login.upper())

    issue_refs = {item.ref for item in result.items if item.kind in (ISSUE_DUE, ISSUE_START)}
    assert cw.key("late_for_version") in issue_refs
    # Priya's own issues and the unassigned one are filtered out in SQL.
    assert not issue_refs & {cw.key("due_dec_2"), cw.key("predecessor"), cw.key("after_hidden")}
    assert [i.ref for i in result.overdue] == [cw.key("long_overdue")]
    assert find(result, RECURRING, title="Weekly report")
    # Versions and sprints are the project's dates: they stay.
    assert find(result, VERSION) and find(result, SPRINT)
    assert SECRET not in everything(result)


async def test_assignee_me_is_the_reader(db_session: AsyncSession, cw: CalendarWorld) -> None:
    result = await assigned(db_session, cw.priya, cw, "me")

    refs = {item.ref for item in result.items if item.kind in (ISSUE_DUE, ISSUE_START)}
    assert refs == {cw.key("due_dec_2"), cw.key("predecessor"), cw.key("after_hidden")}
    assert not find(result, RECURRING)  # the pattern assigns Alex
    assert result.overdue == []


async def test_assignee_outside_a_project_scope_is_422(db_session: AsyncSession, cw: CalendarWorld) -> None:
    window = parse_window("2026-12-01", "2026-12-31", tz="UTC")
    with pytest.raises(ValidationError) as caught:
        await _calendar.items(db_session, cw.alex, "me", window, now=NOW, assignee="me")
    assert caught.value.field == "assignee"


async def test_hidden_and_unknown_assignees_get_the_same_404(db_session: AsyncSession, cw: CalendarWorld) -> None:
    # Priya may list the members of the projects she reaches only: Omar is hidden from her.
    with pytest.raises(NotFoundError) as hidden:
        await assigned(db_session, cw.priya, cw, cw.omar.login)
    with pytest.raises(NotFoundError) as unknown:
        await assigned(db_session, cw.priya, cw, "nobody_by_this_name")
    assert type(hidden.value) is type(unknown.value)
    assert str(hidden.value).replace(cw.omar.login, "X") == str(unknown.value).replace("nobody_by_this_name", "X")
    # The admin may list Omar: the filter applies (he has nothing in the home project).
    result = await assigned(db_session, cw.world.admin, cw, cw.omar.login)
    assert not [item for item in result.items if item.kind in (ISSUE_DUE, ISSUE_START)]
