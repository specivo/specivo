"""A project's settings for requests: which client messages of its chats wait for staff, and for how long.

Stored in ``projects.settings`` as given (``PATCH /projects/{key}/``); what is
missing or unusable takes the default. The gaps are counted in the project's
working hours (:mod:`specivo.services.working_hours`), in its own time zone or
else the instance's. A change moves the times the waiting requests are due
(``chat_request_reminders.after_settings_change``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.schemas.working_hours import WorkingHours, minutes_of
from specivo.services.working_hours import WorkCalendar

RequestRule = Literal["every_client_message", "marked_only"]
EVERY_CLIENT_MESSAGE: RequestRule = "every_client_message"
MARKED_ONLY: RequestRule = "marked_only"

RULE_SETTING = "conversation_request_rule"
REQUIRES_ISSUE_SETTING = "request_requires_issue"
ON_CALENDAR_SETTING = "requests_on_calendar"
REACTION_ANSWERS_SETTING = "staff_reaction_answers"
GAP_SETTING = "request_gap_hours"
ISSUE_GAP_SETTING = "request_issue_gap_hours"
WORKING_HOURS_SETTING = "working_hours"
#: Stored under the names the API has.
SETTINGS: tuple[str, ...] = (
    RULE_SETTING,
    REQUIRES_ISSUE_SETTING,
    ON_CALENDAR_SETTING,
    REACTION_ANSWERS_SETTING,
    GAP_SETTING,
    ISSUE_GAP_SETTING,
)
#: The instance's setting that stands in for a project without a time zone.
INSTANCE_TIMEZONE_SETTING = "default_timezone"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_GAP_HOURS = 4
DEFAULT_ISSUE_GAP_HOURS = 24
#: A quarter of an hour, and six weeks of eight-hour days.
MIN_GAP_HOURS = 0.25
MAX_GAP_HOURS = 240


def _hours(settings: Mapping[str, Any], name: str, default: int) -> float:
    value = settings.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return value if MIN_GAP_HOURS <= value <= MAX_GAP_HOURS else default


def working_hours(settings: Mapping[str, Any] | None) -> WorkingHours:
    try:
        return WorkingHours.model_validate((settings or {}).get(WORKING_HOURS_SETTING) or {})
    except ValidationError:  # nobody can set it through the API; a time zone may be dropped from the database
        return WorkingHours()


def calendar_of(hours: WorkingHours, instance_timezone: str) -> WorkCalendar:
    """*hours* as the calendar that counts them; in UTC when the instance's time zone is not one."""

    def _in(timezone: str) -> WorkCalendar:
        return WorkCalendar(
            timezone=timezone,
            weekdays=frozenset(hours.weekdays),
            start=minutes_of(hours.start),
            end=minutes_of(hours.end),
            holidays=frozenset(hours.holidays),
        )

    try:
        return _in(hours.timezone or instance_timezone)
    except ValueError, KeyError, OSError:  # as zoneinfo refuses a name
        return _in(DEFAULT_TIMEZONE)


def in_effect(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """The settings with their defaults, by the names the API shows them under."""
    stored = settings or {}
    return {
        RULE_SETTING: MARKED_ONLY if stored.get(RULE_SETTING) == MARKED_ONLY else EVERY_CLIENT_MESSAGE,
        REQUIRES_ISSUE_SETTING: stored.get(REQUIRES_ISSUE_SETTING) is True,
        ON_CALENDAR_SETTING: stored.get(ON_CALENDAR_SETTING) is not False,
        REACTION_ANSWERS_SETTING: stored.get(REACTION_ANSWERS_SETTING) is True,
        GAP_SETTING: _hours(stored, GAP_SETTING, DEFAULT_GAP_HOURS),
        ISSUE_GAP_SETTING: _hours(stored, ISSUE_GAP_SETTING, DEFAULT_ISSUE_GAP_HOURS),
    }


async def instance_timezone(session: AsyncSession) -> str:
    from specivo.services.settings_service import SettingsService

    return await SettingsService().get(session, INSTANCE_TIMEZONE_SETTING) or DEFAULT_TIMEZONE


def request_rules(
    settings: Mapping[str, Any] | None, instance_timezone: str = DEFAULT_TIMEZONE
) -> conversations.RequestRules:
    effective = in_effect(settings)
    return conversations.RequestRules(
        every_client_message=effective[RULE_SETTING] == EVERY_CLIENT_MESSAGE,
        requires_issue=effective[REQUIRES_ISSUE_SETTING],
        reaction_answers=effective[REACTION_ANSWERS_SETTING],
        gap=timedelta(hours=effective[GAP_SETTING]),
        issue_gap=timedelta(hours=effective[ISSUE_GAP_SETTING]),
        calendar=calendar_of(working_hours(settings), instance_timezone),
    )
