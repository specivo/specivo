"""The settings for requests: defaults, and values nobody can have set through the API."""

from __future__ import annotations

from datetime import timedelta

import pytest

from specivo.services.conversation_request_settings import SETTINGS, in_effect, request_rules


def test_defaults() -> None:
    for settings in (None, {}):
        rules = request_rules(settings)
        assert (rules.every_client_message, rules.requires_issue, rules.reaction_answers) == (True, False, False)
        assert (rules.gap, rules.issue_gap) == (timedelta(hours=4), timedelta(hours=24))
        assert set(in_effect(settings)) == set(SETTINGS)


def test_what_is_set() -> None:
    rules = request_rules(
        {
            "conversation_request_rule": "marked_only",
            "request_requires_issue": True,
            "staff_reaction_answers": True,
            "request_gap_hours": 1.5,
            "request_issue_gap_hours": 48,
        }
    )
    assert (rules.every_client_message, rules.requires_issue, rules.reaction_answers) == (False, True, True)
    assert (rules.gap, rules.issue_gap) == (timedelta(hours=1.5), timedelta(hours=48))


@pytest.mark.parametrize("value", [0, 0.2, -1, 240.5, True, "4", None, float("nan")])
def test_unusable_hours_take_the_default(value: object) -> None:
    assert request_rules({"request_gap_hours": value}).gap == timedelta(hours=4)


def test_an_unknown_rule_is_the_default() -> None:
    assert request_rules({"conversation_request_rule": "never", "request_requires_issue": "yes"}) == request_rules({})
