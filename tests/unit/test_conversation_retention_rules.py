"""How long conversations are kept: cutoffs at the ends of months and years, the shortest wins, nothing is longer."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from specivo.conversations.services import retention
from specivo.conversations.services.retention import Rules
from specivo.core.config import Settings, get_settings
from specivo.core.exceptions import ValidationError
from specivo.services import conversation_retention

MONTHS = {"chat": 24, "email": 36, "meeting": 0}


@pytest.mark.parametrize(
    ("kind", "at", "first"),
    [
        ("chat", datetime(2031, 5, 1, tzinfo=UTC), date(2029, 5, 1)),
        ("chat", datetime(2031, 5, 31, 23, 59, 59, tzinfo=UTC), date(2029, 5, 1)),
        ("chat", datetime(2032, 1, 1, tzinfo=UTC), date(2030, 1, 1)),
        ("chat", datetime(2031, 12, 31, 23, 59, tzinfo=UTC), date(2029, 12, 1)),
        ("email", datetime(2032, 2, 29, tzinfo=UTC), date(2029, 2, 1)),
        # 01:00 on the 1st in Bangkok is still the month before in UTC.
        ("chat", datetime(2032, 1, 1, 1, tzinfo=timezone(timedelta(hours=7))), date(2029, 12, 1)),
        ("meeting", datetime(2031, 5, 1, tzinfo=UTC), None),
    ],
)
def test_the_oldest_month_kept(kind: str, at: datetime, first: date | None) -> None:
    assert Rules(MONTHS).first_month(kind, at) == first
    floor = Rules(MONTHS).floor(kind, 1, None, at)
    assert (floor.date() if floor else None) == first


@pytest.mark.parametrize(
    ("project", "own", "at", "floor"),
    [
        (None, 30, datetime(2031, 5, 10, 3, 20, tzinfo=UTC), datetime(2031, 4, 10, tzinfo=UTC)),
        (30, None, datetime(2032, 3, 1, tzinfo=UTC), datetime(2032, 1, 31, tzinfo=UTC)),
        (90, 30, datetime(2031, 5, 10, tzinfo=UTC), datetime(2031, 4, 10, tzinfo=UTC)),
        (30, 90, datetime(2031, 5, 10, tzinfo=UTC), datetime(2031, 4, 10, tzinfo=UTC)),
        # Longer than the instance keeps (it was lowered since): the instance wins.
        (None, 4000, datetime(2031, 5, 10, tzinfo=UTC), datetime(2029, 5, 1, tzinfo=UTC)),
    ],
)
def test_the_shortest_wins(project: int | None, own: int | None, at: datetime, floor: datetime) -> None:
    rules = Rules(MONTHS, {7: project} if project else {})
    assert rules.floor("chat", 7, own, at) == floor


def test_days_are_for_chats_and_mail() -> None:
    rules = Rules({**MONTHS, "meeting": 12}, {7: 30})
    at = datetime(2031, 5, 10, tzinfo=UTC)
    assert rules.floor("meeting", 7, 30, at) == datetime(2030, 5, 1, tzinfo=UTC)
    assert rules.floor("email", 7, None, at) == datetime(2031, 4, 10, tzinfo=UTC)
    assert Rules(dict.fromkeys(MONTHS, 0), {7: 30}).floor("chat", 7, None, at) == datetime(2031, 4, 10, tzinfo=UTC)


def test_a_cutoff_before_any_stored_time_keeps_everything() -> None:
    at = datetime(2026, 12, 28, tzinfo=UTC)
    longest = Rules(dict.fromkeys(MONTHS, 1200), {7: 36_500})
    assert longest.first_month("chat", at) is None
    assert longest.floor("chat", 7, 36_500, at) is None
    assert Rules(MONTHS, {7: 36_500}).floor("chat", 7, None, at) == datetime(2024, 12, 1, tzinfo=UTC)


def test_the_defaults() -> None:
    fields = Settings.model_fields
    names = ("chat", "email", "meeting")
    assert [fields[f"conversation_retention_{name}_months"].default for name in names] == [24, 36, 0]


def test_more_days_than_the_instance_keeps_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 24)
    monkeypatch.setattr(get_settings(), "conversation_retention_email_months", 36)
    retention.require_shorter(730)
    with pytest.raises(ValidationError) as refused:
        retention.require_shorter(731)
    assert refused.value.details["max_days"] == 730
    retention.require_shorter(1000, ("email",))
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 0)
    monkeypatch.setattr(get_settings(), "conversation_retention_email_months", 0)
    retention.require_shorter(36_500)


@pytest.mark.parametrize(
    ("stored", "days"), [(30, 30), (None, None), (0, None), (-1, None), (True, None), ("30", None), (1.5, None)]
)
def test_only_a_usable_project_setting_counts(stored: object, days: int | None) -> None:
    assert conversation_retention.retention_days({"conversation_retention_days": stored}) == days


@pytest.mark.parametrize(
    ("now", "run"),
    [
        (datetime(2031, 12, 31, 3, 19, tzinfo=UTC), datetime(2031, 12, 31, 3, 20, tzinfo=UTC)),
        (datetime(2031, 12, 31, 3, 20, tzinfo=UTC), datetime(2032, 1, 1, 3, 20, tzinfo=UTC)),
    ],
)
def test_the_next_run(now: datetime, run: datetime) -> None:
    assert conversation_retention.next_run(now) == run
