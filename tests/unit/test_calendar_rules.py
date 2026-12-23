"""Calendar rules without a database: markers, the reader's "today", the window, scopes, kinds and the text form."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from specivo.core.exceptions import ValidationError
from specivo.core.time_window import parse_window
from specivo.mcp.tools.agenda import agenda_text, day_heading, item_line
from specivo.services.calendar_access import parse_scope
from specivo.services.calendar_markers import Deadline, IssueFacts, Predecessor, issue_rules, version_rules
from specivo.services.calendar_model import (
    DUE_AFTER_SPRINT,
    DUE_AFTER_VERSION,
    ISSUE_DUE,
    ISSUE_START,
    OVERDUE,
    SPRINT,
    STARTS_BEFORE_PREDECESSOR_ENDS,
    VERSION_OVERDUE,
    CalendarItem,
    CalendarResult,
    CalendarScope,
    Marker,
)
from specivo.services.calendar_service import calendar_window, default_kinds, parse_kinds

pytestmark = pytest.mark.unit

TODAY = date(2026, 12, 3)
#: 18:00 UTC on 2 Dec is 01:00 on 3 Dec in Bangkok.
NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)
V_1_DEC = Deadline("1.4.0", date(2026, 12, 1))
S_4_DEC = Deadline("Sprint 12", date(2026, 12, 4))


def facts(due: date | None = None, start: date | None = None, *, closed: bool = False) -> IssueFacts:
    return IssueFacts(1, start, due, closed)


@pytest.mark.parametrize(
    ("issue", "version", "sprint", "preds", "expected"),
    [
        # overdue: before today only, open only
        (facts(date(2026, 12, 2)), None, None, (), {OVERDUE}),
        (facts(date(2026, 12, 3)), None, None, (), set()),
        (facts(date(2026, 12, 2), closed=True), None, None, (), set()),
        (facts(None, date(2026, 11, 1)), None, None, (), set()),
        # due_after_version: strictly after the version's date
        (facts(date(2026, 12, 5)), V_1_DEC, None, (), {DUE_AFTER_VERSION}),
        (facts(date(2026, 12, 1)), V_1_DEC, None, (), {OVERDUE}),
        (facts(date(2026, 12, 5)), Deadline("1.5.0", None), None, (), set()),
        (facts(None, date(2026, 12, 5)), V_1_DEC, None, (), set()),
        # due_after_sprint: strictly after the sprint's end
        (facts(date(2026, 12, 6)), None, S_4_DEC, (), {DUE_AFTER_SPRINT}),
        (facts(date(2026, 12, 4)), None, S_4_DEC, (), set()),
        # a broken predecessor, and everything at once
        (
            facts(date(2026, 12, 8)),
            None,
            None,
            (Predecessor("ACME-12", date(2026, 12, 6)),),
            {STARTS_BEFORE_PREDECESSOR_ENDS},
        ),
        (
            facts(date(2026, 12, 6)),
            V_1_DEC,
            S_4_DEC,
            (Predecessor("ACME-12", date(2026, 12, 6)),),
            {DUE_AFTER_VERSION, DUE_AFTER_SPRINT, STARTS_BEFORE_PREDECESSOR_ENDS},
        ),
        (facts(date(2026, 12, 6), closed=True), V_1_DEC, S_4_DEC, (Predecessor("ACME-12", date(2026, 12, 6)),), set()),
    ],
)
def test_issue_marker_rules(issue, version, sprint, preds, expected) -> None:
    markers = issue_rules(issue, TODAY, version=version, sprint=sprint, predecessors=preds)
    assert {m.code for m in markers} == expected


def test_only_overdue_is_not_at_risk() -> None:
    assert not Marker(OVERDUE).at_risk
    assert all(Marker(code).at_risk for code in (DUE_AFTER_VERSION, DUE_AFTER_SPRINT, VERSION_OVERDUE))
    item = CalendarItem(ISSUE_DUE, "t", "/u", "ACME", date(2026, 12, 1), markers=(Marker(OVERDUE),))
    assert not item.at_risk


@pytest.mark.parametrize(
    ("status", "on", "has_open", "expected"),
    [
        ("open", date(2026, 12, 1), True, {VERSION_OVERDUE}),
        ("locked", date(2026, 12, 1), True, {VERSION_OVERDUE}),
        ("open", date(2026, 12, 1), False, set()),
        ("closed", date(2026, 12, 1), True, set()),
        ("open", TODAY, True, set()),
        ("open", None, True, set()),
    ],
)
def test_version_marker_rules(status, on, has_open, expected) -> None:
    assert {m.code for m in version_rules(status, on, TODAY, has_open_issues=has_open)} == expected


def test_marker_reasons() -> None:
    assert Marker(DUE_AFTER_VERSION, name="1.4.0", on=date(2026, 12, 1)).reason == "1.4.0: 2026-12-01"
    assert (
        Marker(STARTS_BEFORE_PREDECESSOR_ENDS, ref="ACME-12", on=date(2026, 12, 6)).reason == "ACME-12 due 2026-12-06"
    )


# ---------------------------------------------------------------------------
# Today and the window, in the reader's zone
# ---------------------------------------------------------------------------


def test_today_is_the_readers() -> None:
    assert calendar_window(None, "Asia/Bangkok", NOW).today == date(2026, 12, 3)
    assert calendar_window(None, "UTC", NOW).today == date(2026, 12, 2)
    assert calendar_window(None, "Not/AZone", NOW).today == date(2026, 12, 2)


def test_the_default_window_is_today_and_seven_days_after() -> None:
    window = calendar_window(None, "Asia/Bangkok", NOW)
    assert (window.first_day, window.last_day, window.days) == (date(2026, 12, 3), date(2026, 12, 10), 8)
    assert window.since == datetime(2026, 12, 3, tzinfo=ZoneInfo("Asia/Bangkok"))
    assert window.zone_name == "Asia/Bangkok"


def test_one_bound_gets_the_other_by_default() -> None:
    zone = "Asia/Bangkok"
    only_since = calendar_window(parse_window("2026-12-10", None, tz=zone), zone, NOW)
    assert (only_since.first_day, only_since.last_day) == (date(2026, 12, 10), date(2026, 12, 17))
    only_until = calendar_window(parse_window(None, "2026-12-10", tz=zone), zone, NOW)
    assert (only_until.first_day, only_until.last_day) == (date(2026, 12, 3), date(2026, 12, 10))


def test_dates_are_the_readers_days() -> None:
    window = calendar_window(parse_window("2026-12-01", "2026-12-07", tz="Asia/Bangkok"), "Asia/Bangkok", NOW)
    assert window.since == datetime(2026, 11, 30, 17, 0, tzinfo=UTC)
    assert (window.first_day, window.last_day, window.days) == (date(2026, 12, 1), date(2026, 12, 7), 7)
    assert window.has_day(date(2026, 12, 7)) and not window.has_day(date(2026, 12, 8))
    assert window.overlaps(date(2026, 11, 20), date(2026, 12, 1))
    assert not window.overlaps(date(2026, 11, 20), date(2026, 11, 30))


def test_an_empty_window_holds_nothing() -> None:
    window = calendar_window(parse_window("2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z"), "UTC", NOW)
    assert window.empty and window.days == 0 and not window.has_day(date(2026, 12, 1))


@pytest.mark.parametrize(("since", "until"), [("2026-01-01", "2027-01-02"), ("2025-12-01", "2026-12-31")])
def test_a_window_over_366_days_is_refused(since: str, until: str) -> None:
    with pytest.raises(ValidationError) as caught:
        calendar_window(parse_window(since, until), "UTC", NOW)
    assert caught.value.field == "until"


def test_as_of_is_refused() -> None:
    with pytest.raises(ValidationError):
        calendar_window(parse_window(as_of="2026-12-01"), "UTC", NOW)


# ---------------------------------------------------------------------------
# Scopes and kinds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, CalendarScope("me")),
        ("", CalendarScope("me")),
        (" ME ", CalendarScope("me")),
        ("project:ACME", CalendarScope("project", "ACME")),
        ("user: dana ", CalendarScope("user", "dana")),
    ],
)
def test_parse_scope(text, expected) -> None:
    assert parse_scope(text) == expected


@pytest.mark.parametrize("text", ["project:", "user", "team:x", "project:" + "A" * 300, "me:x"])
def test_bad_scopes(text: str) -> None:
    with pytest.raises(ValidationError) as caught:
        parse_scope(text)
    assert caught.value.field == "scope"


def test_parse_kinds() -> None:
    assert parse_kinds(None) == default_kinds()
    assert "issue_span" not in default_kinds()
    assert parse_kinds(["issue_due, version", "SPRINT"]) == {"issue_due", "version", "sprint"}
    with pytest.raises(ValidationError) as caught:
        parse_kinds(["request"])
    assert caught.value.field == "kinds"


# ---------------------------------------------------------------------------
# The text form: grouped by day
# ---------------------------------------------------------------------------


def _result() -> CalendarResult:
    window = calendar_window(parse_window("2026-12-03", "2026-12-09", tz="Asia/Bangkok"), "Asia/Bangkok", NOW)
    late = Marker(DUE_AFTER_VERSION, name="1.4.0", on=date(2026, 12, 1))
    items = [
        CalendarItem(
            ISSUE_DUE,
            "Export invoices",
            "/issue/ACME-41/",
            "ACME",
            date(2026, 12, 3),
            ref="ACME-41",
            status="In Progress",
            markers=(late,),
        ),
        CalendarItem(
            ISSUE_START, "Payment retries", "/issue/ACME-44/", "ACME", date(2026, 12, 3), ref="ACME-44", status="New"
        ),
        CalendarItem(
            SPRINT,
            "Sprint 12",
            "/projects/ACME/sprints/3/",
            "ACME",
            date(2026, 11, 30),
            end=date(2026, 12, 4),
            status="active",
        ),
        CalendarItem(
            "meeting",
            "Weekly sync",
            "/projects/ACME/meetings/12/",
            "ACME",
            datetime(2026, 12, 7, 3, 0, tzinfo=UTC),
            end=datetime(2026, 12, 7, 3, 45, tzinfo=UTC),
            all_day=False,
            timezone="Asia/Bangkok",
            ref="meeting:ACME/12",
        ),
    ]
    overdue = [
        CalendarItem(
            ISSUE_DUE,
            "Old",
            "/issue/ACME-17/",
            "ACME",
            date(2026, 11, 28),
            ref="ACME-17",
            markers=(Marker(OVERDUE, on=date(2026, 11, 28)),),
        )
    ]
    return CalendarResult(CalendarScope("me"), window, items, overdue)


def test_text_groups_by_day_and_ends_with_overdue() -> None:
    text = agenda_text(_result())
    assert text.splitlines() == [
        "Agenda (me) 2026-12-03..2026-12-09, Asia/Bangkok, today 2026-12-03: 4 items",
        "2026-12-03 Thu",
        "  due   ACME-41 Export invoices [In Progress] !due_after_version(1.4.0: 2026-12-01)",
        "  start ACME-44 Payment retries [New]",
        "  sprint ACME Sprint 12 2026-11-30..2026-12-04 [active]",
        "2026-12-07 Mon",
        "  10:00-10:45 meeting:ACME/12 Weekly sync (Asia/Bangkok)",
        "Overdue (1): ACME-17 (due 2026-11-28)",
    ]


def test_text_names_are_one_line() -> None:
    result = _result()
    forged = CalendarItem(
        ISSUE_DUE,
        "Title\nFORGED line",
        "/u",
        "ACME",
        date(2026, 12, 4),
        ref="ACME-9",
        status="New\nFORGED",
        markers=(Marker(DUE_AFTER_VERSION, name="v\nFORGED", on=date(2026, 12, 1)),),
    )
    line = item_line(forged, result.window)
    assert "\n" not in line and "FORGED" in line


def test_truncated_is_said() -> None:
    result = _result()
    result.truncated = True
    assert "Truncated: more than 2000 items" in agenda_text(result)


def test_a_capped_result_keeps_the_first_items_and_says_it_was_cut() -> None:
    result = _result()
    assert result.capped(len(result.items)) is result and not result.truncated
    cut = result.capped(2)
    assert cut.items == result.items[:2] and cut.truncated
    assert cut.overdue == result.overdue and not cut.overdue_truncated


def test_day_heading() -> None:
    assert day_heading(date(2026, 12, 3)) == "2026-12-03 Thu"
    assert day_heading(date(2026, 12, 3) + timedelta(days=4)) == "2026-12-07 Mon"
