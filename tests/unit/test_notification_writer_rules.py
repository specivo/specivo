"""The notification writer's pure rules: precedence, defaults, agent activity, the e-mail delay, the mail body."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from specivo.models.user import User
from specivo.services import notification_mail
from specivo.services.notification_mail import IssueMail, build_payload
from specivo.services.notification_preferences import DEFAULT_CHANNELS, agent_activity, email_delay
from specivo.services.notification_writer import (
    Candidate,
    agent_filter_allows,
    can_be_mailed,
    is_automation,
    strongest,
)

pytestmark = pytest.mark.unit


def _user(**fields: object) -> User:
    base: dict[str, object] = {
        "login": "nwu_person",
        "email": "person@example.com",
        "is_service_account": False,
        "is_anonymous": False,
        "preferences": {},
    }
    return User(**(base | fields))


@pytest.mark.parametrize(
    ("candidates", "expected"),
    [
        ([("comment", "watching"), ("mention", "mentioned")], ("mention", "mentioned")),
        ([("status_change", "assigned"), ("assignment", "assigned")], ("assignment", "assigned")),
        ([("comment", "assigned"), ("comment", "reply")], ("comment", "reply")),
        ([("comment", "watching"), ("comment", "author")], ("comment", "author")),
        ([("issue_change", "watching")], ("issue_change", "watching")),
    ],
)
def test_the_strongest_candidate_wins(candidates, expected) -> None:
    assert strongest(Candidate(k, r) for k, r in candidates) == Candidate(*expected)


def test_defaults_follow_the_owner_decisions() -> None:
    assert DEFAULT_CHANNELS == {
        "direct": (True, True),
        "comments": (True, True),
        "changes": (True, False),
        "system": (True, True),
    }


@pytest.mark.parametrize(
    ("prefs", "expected"),
    [
        ({}, "all"),
        ({"notifications": {"agent_activity": "important"}}, "important"),
        ({"notifications": {"agent_activity": "none"}}, "none"),
        ({"notifications": {"agent_activity": "loud"}}, "all"),
        ({"notifications": "broken"}, "all"),
    ],
)
def test_agent_activity_reads_the_user_setting(prefs, expected) -> None:
    assert agent_activity(_user(preferences=prefs)) == expected


@pytest.mark.parametrize(
    ("setting", "direct", "comments"),
    [("all", True, True), ("important", True, False), ("none", False, False)],
)
def test_agent_activity_lets_through(setting, direct, comments) -> None:
    user = _user(preferences={"notifications": {"agent_activity": setting}})
    assert agent_filter_allows(user, "direct") is direct
    assert agent_filter_allows(user, "comments") is comments
    assert agent_filter_allows(user, "changes") is comments


@pytest.mark.parametrize(("raw", "minutes"), [(None, 10), (0, 0), (25, 25), (500, 60), (-3, 0), ("x", 10)])
def test_email_delay_is_clamped(raw, minutes) -> None:
    prefs = {} if raw is None else {"notifications": {"email_delay_minutes": raw}}
    assert email_delay(_user(preferences=prefs)) == timedelta(minutes=minutes)


def test_automation_is_a_service_account_or_a_reserved_login() -> None:
    assert is_automation(_user(is_service_account=True))
    assert is_automation(_user(login="$git"))
    assert not is_automation(_user())
    assert not is_automation(None)


def test_service_accounts_and_users_without_an_address_are_never_mailed() -> None:
    assert can_be_mailed(_user())
    assert not can_be_mailed(_user(is_service_account=True))
    assert not can_be_mailed(_user(email=""))


def _mail(**fields: object) -> IssueMail:
    base: dict[str, object] = {
        "kind": "mention",
        "to_email": "person@example.com",
        "language": "en",
        "timezone": "UTC",
        "issue_id": 7,
        "issue_key": "NWU-7",
        "issue_subject": "NWU subject",
        "project_id": 1,
        "actor_id": 3,
        "actor_name": "Dana Reed",
        "occurred_at": datetime(2026, 11, 6, 14, 5, tzinfo=UTC),
    }
    return IssueMail(**(base | fields))  # type: ignore[arg-type]


def test_a_mention_in_a_description_links_to_the_issue() -> None:
    payload = build_payload(_mail())
    assert payload.event_type == "mention"
    assert payload.comment_text is None
    assert payload.body_plain == "NWU subject"
    assert payload.event_text == "Dana Reed mentioned you"


def test_a_mail_without_an_actor_names_someone() -> None:
    assert build_payload(_mail(kind="status_change", actor_name=None)).event_text == "Updated by Someone"


def test_one_failing_mail_does_not_stop_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = MagicMock()
    channel.is_configured_for_user.return_value = True
    channel.dispatch.side_effect = [RuntimeError("broker"), None]
    monkeypatch.setattr(notification_mail, "get_channel", lambda key: channel)

    notification_mail.send([_mail(to_email="a@example.com"), _mail(to_email="b@example.com")])

    assert [c.args[1] for c in channel.dispatch.call_args_list] == [
        {"email": "a@example.com"},
        {"email": "b@example.com"},
    ]
