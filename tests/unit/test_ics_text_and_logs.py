"""ICS text escaping, UID stability, the options' stored shape, and the feed token kept out of logs."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

import pytest
from icalendar import Calendar

from specivo.core.app_url import absolute_url
from specivo.core.logging import FeedTokenFilter, install_feed_token_redaction, redact_feed_tokens
from specivo.models.user import User
from specivo.services.calendar_model import ISSUE_DUE, ISSUE_SPAN, VERSION, CalendarItem
from specivo.services.ics_events import FeedContext, clean_text
from specivo.services.ics_service import (
    FEED_ISSUES,
    FEED_RECURRING,
    SPAN_SPAN,
    FeedOptions,
    _default_event,
    empty_calendar,
    feed_kinds,
)

pytestmark = pytest.mark.unit

TOKEN = "AbCdEfGh" + "x" * 35
CHANGED = datetime(2026, 11, 20, 8, 30, tzinfo=UTC)


def ctx() -> FeedContext:
    owner = User(id=7, login="alex", display_name="Alex", timezone="Asia/Bangkok", language="en")
    return FeedContext(
        owner=owner,
        options=FeedOptions(feed_kinds()),
        host="tracker.example.com",
        now=CHANGED,
        since=CHANGED,
        until=CHANGED,
        assignees={41: "Alex Chen"},
    )


def issue_item(title: str, **fields: object) -> CalendarItem:
    base: dict = {
        "kind": ISSUE_DUE,
        "title": title,
        "url": "/issue/ACME-41/",
        "project_key": "ACME",
        "start": date(2026, 12, 3),
        "ref": "ACME-41",
        "status": "In Progress",
        "source_id": 41,
        "updated_at": CHANGED,
        "lock_version": 4,
    }
    return CalendarItem(**{**base, **fields})


def serialized(item: CalendarItem) -> str:
    event = _default_event(item, ctx())
    assert event is not None
    cal = empty_calendar("Feed")
    cal.add_component(event)
    return cal.to_ical().decode()


def test_summary_escapes_commas_semicolons_and_keeps_thai() -> None:
    text = serialized(issue_item("Invoices, refunds; and ภาษีมูลค่าเพิ่ม"))
    unfolded = text.replace("\r\n ", "")
    assert "SUMMARY:ACME-41 Invoices\\, refunds\\; and ภาษีมูลค่าเพิ่ม\r\n" in unfolded
    (event,) = Calendar.from_ical(text.encode()).walk("VEVENT")
    assert str(event.get("summary")) == "ACME-41 Invoices, refunds; and ภาษีมูลค่าเพิ่ม"


def test_a_newline_in_a_title_cannot_start_a_property() -> None:
    text = serialized(issue_item("Plan\r\nATTENDEE:mailto:x@example.com\nEND:VEVENT\x00\x1b"))
    assert "\r\nATTENDEE" not in text
    assert "\r\nEND:VEVENT\r\nEND:VEVENT" not in text
    (event,) = Calendar.from_ical(text.encode()).walk("VEVENT")
    assert event.get("attendee") is None
    assert str(event.get("summary")) == "ACME-41 Plan ATTENDEE:mailto:x@example.com END:VEVENT"


def test_clean_text_drops_control_characters_and_keeps_line_breaks() -> None:
    assert clean_text("a\x00b\x07c\r\nd") == "abc\nd"
    assert clean_text("a\r\n  b", single_line=True) == "a b"
    # C1 controls go; NEL and the Unicode line and paragraph separators are line breaks like CR/LF.
    assert clean_text("a\x9bb\u2028c\x85d\u2029e") == "ab\nc\nd\ne"
    assert clean_text("a\u2028b", single_line=True) == "a b"


def test_the_calendar_header_escapes_its_name_and_says_how_often_to_refresh() -> None:
    body = empty_calendar("Team; plans, Q1\\x\u2028next").to_ical().decode()
    assert "X-WR-CALNAME:Team\\; plans\\, Q1\\\\x next\r\n" in body
    assert "REFRESH-INTERVAL;VALUE=DURATION:PT15M\r\n" in body
    assert "X-PUBLISHED-TTL:PT15M\r\n" in body


def test_an_all_day_issue_event_has_dates_and_an_exclusive_end() -> None:
    (event,) = Calendar.from_ical(serialized(issue_item("Export")).encode()).walk("VEVENT")
    assert event.decoded("dtstart") == date(2026, 12, 3)
    assert event.decoded("dtend") == date(2026, 12, 4)
    assert "DTSTART;VALUE=DATE:20261203" in event.to_ical().decode()
    assert int(event.get("sequence")) == 4
    assert event.decoded("dtstamp") == CHANGED
    url = absolute_url("/issue/ACME-41/")
    assert str(event.get("description")) == f"Status: In Progress\nAssignee: Alex Chen\n{url}"
    assert str(event.get("url")) == url


def test_a_span_ends_the_day_after_the_due_date() -> None:
    item = issue_item("Span", kind=ISSUE_SPAN, start=date(2026, 12, 4), end=date(2026, 12, 9))
    (event,) = Calendar.from_ical(serialized(item).encode()).walk("VEVENT")
    assert (event.decoded("dtstart"), event.decoded("dtend")) == (date(2026, 12, 4), date(2026, 12, 10))


def test_uids_are_stable_and_name_the_kind_and_host() -> None:
    first = _default_event(issue_item("Export"), ctx())
    again = _default_event(issue_item("Export renamed", lock_version=5), ctx())
    version = _default_event(issue_item("1.4.0", kind=VERSION, ref=None, source_id=41), ctx())
    assert first is not None and again is not None and version is not None
    assert str(first.get("uid")) == str(again.get("uid")) == "issue-41@tracker.example.com"
    assert str(version.get("uid")) == "version-41@tracker.example.com"


def test_options_are_stored_with_alarms_off_and_read_back_tolerantly() -> None:
    options = FeedOptions(frozenset({FEED_ISSUES, FEED_RECURRING}), SPAN_SPAN)
    assert options.stored() == {"kinds": ["issues", "recurring"], "issue_span": "span", "alarms": False}
    assert FeedOptions.from_stored(options.stored()) == options
    # Retired kinds never widen a feed to every kind; a row with no list at all reads as every kind.
    assert FeedOptions.from_stored({"kinds": ["gone"], "issue_span": "odd"}) == FeedOptions(frozenset())
    assert FeedOptions.from_stored({"kinds": ["gone", "issues"]}) == FeedOptions(frozenset({FEED_ISSUES}))
    assert FeedOptions.from_stored(None) == FeedOptions(feed_kinds())


def test_redaction_keeps_the_prefix_only() -> None:
    line = f'203.0.113.5 - "GET /hidden/calendar/feeds/{TOKEN}.ics HTTP/1.1" 200'
    assert redact_feed_tokens(line) == '203.0.113.5 - "GET /hidden/calendar/feeds/AbCdEfGh....ics HTTP/1.1" 200'


def test_a_uvicorn_access_line_reaches_the_handlers_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_feed_token_redaction()
    access = logging.getLogger("uvicorn.access")
    previous = access.level
    access.setLevel(logging.INFO)
    try:
        with caplog.at_level(logging.INFO, logger="uvicorn.access"):
            access.info(
                '%s - "%s %s HTTP/%s" %d', "203.0.113.5:4242", "GET", f"/calendar/feeds/{TOKEN}.ics", "1.1", 200
            )
    finally:
        access.setLevel(previous)
    assert caplog.records, "the access line was logged"
    assert TOKEN not in caplog.text
    assert "/calendar/feeds/AbCdEfGh...." in caplog.text


@pytest.mark.parametrize("formatter", ["plain", "json", "sanitized_json"])
def test_a_logged_exception_naming_the_url_is_redacted(formatter: str) -> None:
    """A real ``logger.exception`` through a filtered handler: the traceback is formatted after the filter ran."""
    import io

    from specivo.core import logging as app_logging

    formatters = {
        "plain": logging.Formatter("%(message)s"),
        "json": app_logging._JSONFormatter(),
        "sanitized_json": app_logging._SanitizedJSONFormatter(),
    }
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatters[formatter])
    handler.addFilter(FeedTokenFilter())
    logger = logging.getLogger(f"tests.feed_token_traceback.{formatter}")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        try:
            raise RuntimeError(f"upstream failed for /calendar/feeds/{TOKEN}.ics")
        except RuntimeError:
            logger.exception("Feed failed", stack_info=True)
    finally:
        logger.removeHandler(handler)
    written = stream.getvalue()
    assert "RuntimeError" in written
    assert TOKEN not in written
    assert "/calendar/feeds/AbCdEfGh..." in written


def test_a_failing_row_detail_never_reaches_a_log() -> None:
    """PostgreSQL repeats a violating row (a passage's text, say) in its DETAIL: only the fact is logged."""
    import logging

    from specivo.core.logging import FeedTokenFilter, redact_failing_rows

    error = (
        'new row for relation "passages_meeting_default" violates check constraint "ck_attach_2031_09"\n'
        "DETAIL:  Failing row contains (meeting, 0190, 7, The vault code is 4417.\nSecond line).\n"
        "[SQL: UPDATE conv.passages SET text = $1]"
    )
    redacted = redact_failing_rows(error)
    assert "4417" not in redacted and "Second line" not in redacted
    assert "Failing row contains (redacted)" in redacted
    assert redacted.endswith("[SQL: UPDATE conv.passages SET text = $1]")

    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "Could not write: %s", (error,), None)
    FeedTokenFilter().filter(record)
    assert "4417" not in record.getMessage()
    try:
        raise RuntimeError(error)
    except RuntimeError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    FeedTokenFilter().filter(record)
    assert record.exc_text is not None and "4417" not in record.exc_text


@pytest.mark.parametrize(
    "row",
    [
        "Notes\nHINT:  the vault code is 4417",
        "see [SQL: the vault code is 4417]",
        "ValueError: the vault code is 4417",
        "first\n[SQL: fake]\nthe vault code is 4417",
    ],
)
def test_a_row_that_looks_like_the_end_of_the_detail_is_still_cut(row: str) -> None:
    from specivo.core.logging import redact_failing_rows

    error = (
        'new row for relation "passages_meeting_default" violates check constraint "ck_attach_2031_09"\n'
        f"DETAIL:  Failing row contains (meeting, 7, {row}).\n"
        "[SQL: INSERT INTO conv.passages (text) VALUES ($1)]\n(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )
    redacted = redact_failing_rows(error)
    assert "4417" not in redacted
    assert redacted.endswith(
        "[SQL: INSERT INTO conv.passages (text) VALUES ($1)]\n(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )


def test_without_a_sql_tail_everything_after_the_marker_goes() -> None:
    from specivo.core.logging import redact_failing_rows

    assert redact_failing_rows("DETAIL:  Failing row contains (1, secret 4417).") == (
        "DETAIL:  Failing row contains (redacted)"
    )


def test_celery_logging_gets_the_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    from specivo.core.logging import FeedTokenFilter
    from specivo.tasks import _redact_worker_logs

    handler = logging.StreamHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        _redact_worker_logs()
        assert any(isinstance(f, FeedTokenFilter) for f in handler.filters)
    finally:
        root.removeHandler(handler)
