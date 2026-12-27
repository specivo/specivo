"""A project's settings for requests: which client messages of its chats wait for staff, and for how long.

Stored in ``projects.settings`` as given (``PATCH /projects/{key}/``); what is
missing or unusable takes the default. Hours are plain hours, nights and
weekends included. A change counts for what happens from then on: a request
keeps the time it is due until it is answered or reopened.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Literal

from specivo.conversations import api as conversations

RequestRule = Literal["every_client_message", "marked_only"]
EVERY_CLIENT_MESSAGE: RequestRule = "every_client_message"
MARKED_ONLY: RequestRule = "marked_only"

RULE_SETTING = "conversation_request_rule"
REQUIRES_ISSUE_SETTING = "request_requires_issue"
REACTION_ANSWERS_SETTING = "staff_reaction_answers"
GAP_SETTING = "request_gap_hours"
ISSUE_GAP_SETTING = "request_issue_gap_hours"
#: Stored under the names the API has.
SETTINGS: tuple[str, ...] = (
    RULE_SETTING,
    REQUIRES_ISSUE_SETTING,
    REACTION_ANSWERS_SETTING,
    GAP_SETTING,
    ISSUE_GAP_SETTING,
)
DEFAULT_GAP_HOURS = 4
DEFAULT_ISSUE_GAP_HOURS = 24
#: 90 days.
MAX_GAP_HOURS = 2160


def _hours(settings: Mapping[str, Any], name: str, default: int) -> int:
    value = settings.get(name)
    return value if type(value) is int and 0 < value <= MAX_GAP_HOURS else default


def in_effect(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """The settings with their defaults, by the names the API shows them under."""
    stored = settings or {}
    return {
        RULE_SETTING: MARKED_ONLY if stored.get(RULE_SETTING) == MARKED_ONLY else EVERY_CLIENT_MESSAGE,
        REQUIRES_ISSUE_SETTING: stored.get(REQUIRES_ISSUE_SETTING) is True,
        REACTION_ANSWERS_SETTING: stored.get(REACTION_ANSWERS_SETTING) is True,
        GAP_SETTING: _hours(stored, GAP_SETTING, DEFAULT_GAP_HOURS),
        ISSUE_GAP_SETTING: _hours(stored, ISSUE_GAP_SETTING, DEFAULT_ISSUE_GAP_HOURS),
    }


def request_rules(settings: Mapping[str, Any] | None) -> conversations.RequestRules:
    effective = in_effect(settings)
    return conversations.RequestRules(
        every_client_message=effective[RULE_SETTING] == EVERY_CLIENT_MESSAGE,
        requires_issue=effective[REQUIRES_ISSUE_SETTING],
        reaction_answers=effective[REACTION_ANSWERS_SETTING],
        gap=timedelta(hours=effective[GAP_SETTING]),
        issue_gap=timedelta(hours=effective[ISSUE_GAP_SETTING]),
    )
