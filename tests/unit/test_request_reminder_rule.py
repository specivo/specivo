"""When people are told of a request that waits: levels and times, over nights, weekends and new settings."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from specivo.conversations.models.request import ANSWERED, OPEN, Request
from specivo.conversations.ports import RequestRules
from specivo.conversations.services import request_bursts as bursts
from specivo.conversations.services.request_bursts import Message
from specivo.services.working_hours import WorkCalendar

pytestmark = pytest.mark.unit


def _rules(gap: float = 4, *, requires_issue: bool = False) -> RequestRules:
    """Office hours in Bangkok: 02:00 to 11:00 UTC."""
    return RequestRules(
        every_client_message=True,
        requires_issue=requires_issue,
        reaction_answers=False,
        gap=timedelta(hours=gap),
        issue_gap=timedelta(hours=24),
        calendar=WorkCalendar(timezone="Asia/Bangkok"),
    )


RULES = _rules()
#: Friday 17:00 in Bangkok.
FRIDAY = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
#: Monday noon, four working hours later; and Monday 16:00.
DUE, TWICE = datetime(2026, 12, 7, 5, 0, tzinfo=UTC), datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _request(rules: RequestRules = RULES) -> Request:
    return bursts.open_from(Message(1, FRIDAY, None, None, None), rules)


def _remind(request: Request, now: datetime, rules: RequestRules = RULES) -> None:
    request.reminder_level, request.remind_at = bursts.after_reminder(request, now, rules)
    request.reminded_at = now


def test_a_reminder_when_due_and_one_after_twice_the_gap() -> None:
    request = _request()
    assert (request.due_at, request.remind_at) == (DUE, DUE)
    _remind(request, DUE + timedelta(minutes=4))
    assert (request.reminder_level, request.remind_at) == (1, TWICE)
    _remind(request, TWICE)
    assert (request.reminder_level, request.remind_at) == (2, None)


def test_after_a_late_reminder_people_get_a_whole_gap_to_act() -> None:
    request = _request()
    back = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)  # the server was down until Wednesday, 10:00
    _remind(request, back)
    assert (request.reminder_level, request.remind_at) == (1, back + timedelta(hours=4))


def test_an_answer_ends_it_and_a_needed_issue_begins_another_wait() -> None:
    request = _request()
    _remind(request, DUE)
    bursts.answer(request, DUE + timedelta(hours=1), 2, RULES)
    assert (request.reminder_level, request.remind_at) == (0, None)

    strict = _rules(requires_issue=True)
    request = _request(strict)
    _remind(request, DUE, strict)
    bursts.answer(request, DUE + timedelta(hours=1), 2, strict)
    assert (request.status, request.reminder_level, request.remind_at) == (ANSWERED, 0, request.due_at)
    assert request.due_at == datetime(2026, 12, 9, 7, 0, tzinfo=UTC)  # 24 working hours after Friday 17:00


@pytest.mark.parametrize("close", [lambda r: bursts.link(r, 7), lambda r: bursts.dismiss(r, None, 3)])
def test_an_issue_or_a_dismissal_ends_it(close) -> None:
    request = _request()
    _remind(request, DUE)
    close(request)
    assert (request.reminder_level, request.remind_at) == (0, None)
    assert request.reminded_at == DUE  # until ``settle`` has closed what people were told


def test_an_unlinked_request_is_not_told_of_at_once() -> None:
    request = _request()
    bursts.link(request, 7)
    now = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
    bursts.unlink(request, now, RULES)
    assert (request.status, request.due_at, request.remind_at) == (OPEN, DUE, now + timedelta(hours=4))


def test_new_settings_move_the_times() -> None:
    request = _request()
    now = FRIDAY + timedelta(minutes=5)
    bursts.apply_rules(request, now, _rules(10))
    assert request.due_at == request.remind_at == datetime(2026, 12, 7, 11, 0, tzinfo=UTC)
    bursts.apply_rules(request, now, _rules(4))
    assert request.due_at == request.remind_at == DUE


def test_new_settings_remind_of_nothing_at_once() -> None:
    long, short = _rules(40), _rules(1)
    request = _request(long)
    now = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
    bursts.apply_rules(request, now, short)
    assert request.due_at == datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
    assert request.remind_at == now + timedelta(hours=1)


def test_a_reminder_already_planned_stays_when_the_due_time_does() -> None:
    request = _request()
    back = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
    _remind(request, back)
    planned = request.remind_at
    bursts.apply_rules(request, back + timedelta(hours=1), RULES)
    assert request.remind_at == planned


def test_requests_answered_long_ago_do_not_begin_to_need_an_issue() -> None:
    old = _request()
    bursts.answer(old, DUE, 2, RULES)
    now = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
    bursts.apply_rules(old, now, _rules(requires_issue=True))
    assert (old.status, old.remind_at) == (ANSWERED, None)
    recent = _request()
    bursts.answer(recent, DUE, 2, RULES)
    bursts.apply_rules(recent, DUE, _rules(requires_issue=True))
    assert recent.remind_at == recent.due_at > DUE
    # And nobody is told of it any more once no issue is needed.
    recent.reminder_level = 1
    bursts.apply_rules(recent, DUE, RULES)
    assert (recent.reminder_level, recent.remind_at) == (0, None)


def test_a_longer_gap_takes_a_reminder_back() -> None:
    request = _request()
    _remind(request, DUE)
    bursts.apply_rules(request, DUE + timedelta(minutes=30), _rules(20))
    assert (request.reminder_level, request.remind_at) == (0, request.due_at)
    assert request.due_at > DUE + timedelta(hours=1)


def test_a_new_holiday_moves_the_second_reminder() -> None:
    request = _request(_rules(8))
    due = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)  # Monday 16:00
    _remind(request, due, _rules(8))
    assert request.remind_at == datetime(2026, 12, 8, 8, 0, tzinfo=UTC)
    closed = WorkCalendar(timezone="Asia/Bangkok", holidays=frozenset({date(2026, 12, 8)}))
    bursts.apply_rules(request, due + timedelta(hours=1), replace(_rules(8), calendar=closed))
    assert (request.reminder_level, request.due_at) == (1, due)
    assert request.remind_at == datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


def test_the_first_message_deleted_after_the_reminder() -> None:
    request = _request()
    _remind(request, DUE)
    later = Message(2, DUE - timedelta(minutes=10), None, None, None)
    bursts.shrink(request, [later], RULES, DUE + timedelta(minutes=5))
    assert request.due_at > DUE and (request.reminder_level, request.remind_at) == (0, request.due_at)


def test_a_deleted_first_message_brings_no_put_off_reminder_forward() -> None:
    later = Message(2, FRIDAY + timedelta(minutes=10), None, None, None)
    back = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
    late = _request()
    _remind(late, back)
    bursts.shrink(late, [later], RULES, back + timedelta(minutes=10))
    assert (late.reminder_level, late.remind_at) == (1, back + timedelta(hours=4))
    unlinked = _request()
    bursts.link(unlinked, 7)
    bursts.unlink(unlinked, back, RULES)
    bursts.shrink(unlinked, [later], RULES, back)
    assert unlinked.remind_at == back + timedelta(hours=4)
    # One that was not put off follows its first message.
    plain = _request()
    bursts.shrink(plain, [later], RULES, FRIDAY + timedelta(hours=1))
    assert plain.remind_at == plain.due_at == DUE + timedelta(minutes=10)


def test_a_deleted_first_message_plans_no_reminder_where_there_was_none() -> None:
    strict = _rules(requires_issue=True)
    old = _request()
    bursts.answer(old, DUE, 2, RULES)
    now = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
    bursts.apply_rules(old, now, strict)
    bursts.shrink(old, [Message(3, FRIDAY + timedelta(minutes=10), None, None, None)], strict, now)
    assert (old.status, old.remind_at) == (ANSWERED, None)
