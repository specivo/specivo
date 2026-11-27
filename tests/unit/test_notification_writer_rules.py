"""The notification writer's pure rules: precedence, defaults, agent activity, the e-mail delay, the mail body."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from specivo.models.notification import Notification
from specivo.models.user import User
from specivo.services.notification_email import IssueMail, MailEvent, build_payload, wants_mail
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
        "status": "active",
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
    assert not can_be_mailed(_user(status="locked"))
    assert not can_be_mailed(_user(login="$git"))


AT = datetime(2026, 11, 6, 14, 5, tzinfo=UTC)


def _mail(events: list[MailEvent] | None = None, **fields: object) -> IssueMail:
    base: dict[str, object] = {
        "kind": "mention",
        "reason": "mentioned",
        "to_email": "person@example.com",
        "timezone": "UTC",
        "issue_id": 7,
        "issue_key": "NWU-7",
        "issue_subject": "NWU subject",
        "project_id": 1,
        "actor_id": 3,
        "events": events if events is not None else [MailEvent(actor_name="Dana Reed", occurred_at=AT)],
    }
    return IssueMail(**(base | fields))  # type: ignore[arg-type]


def test_a_mention_in_a_description_links_to_the_issue() -> None:
    payload = build_payload(_mail())
    assert payload.event_type == "mention"
    assert payload.comment_text is None
    assert payload.body_plain == "NWU subject"
    assert payload.event_text == "Dana Reed mentioned you"


def test_a_mail_without_an_actor_names_someone() -> None:
    mail = _mail([MailEvent(actor_name=None, occurred_at=AT)], kind="status_change", reason="watching")
    assert build_payload(mail).event_text == "Updated by Someone"


def test_a_mail_of_several_comments_leads_with_the_group_and_lists_each() -> None:
    events = [
        MailEvent(actor_name="Dana Reed", occurred_at=AT, journal_id=11, comment_text="First NWU note"),
        MailEvent(actor_name="Lee Park", occurred_at=AT + timedelta(minutes=2), journal_id=12, comment_text="Second"),
        MailEvent(
            actor_name="Dana Reed",
            occurred_at=AT + timedelta(minutes=4),
            journal_id=13,
            comment_text="",
            attachment_names=["trace.log"],
        ),
    ]
    payload = build_payload(
        _mail(events, kind="comment", reason="watching", event_count=3, actor_names=["Dana Reed", "Lee Park"])
    )

    text = payload.body_text or ""
    assert text.splitlines()[0] == "3 comments by Dana Reed and Lee Park"
    assert payload.event_text == "3 comments by Dana Reed and Lee Park"
    assert "Dana Reed commented (Nov 6, 2026, 14:05 (UTC))" in text
    assert "Lee Park commented (Nov 6, 2026, 14:07 (UTC))" in text
    assert text.index("First NWU note") < text.index("Second") < text.index("- trace.log")
    # The link goes to the first comment the mail covers.
    assert payload.entity_url is not None and payload.entity_url.endswith("#journal-11")
    assert "First NWU note" in (payload.body_html or "") and "trace.log" in (payload.body_html or "")


def test_a_mail_says_when_it_covers_more_events_than_the_row_keeps() -> None:
    events = [MailEvent(actor_name="Dana Reed", occurred_at=AT)]
    text = build_payload(_mail(events, kind="status_change", reason="watching", event_count=4)).body_text or ""
    assert text.splitlines()[0] == "4 status changes by Someone"
    assert "3 earlier events are not shown here." in text


def test_a_reply_group_says_replies() -> None:
    events = [
        MailEvent(actor_name="Dana Reed", occurred_at=AT, journal_id=1, comment_text="a"),
        MailEvent(actor_name="Dana Reed", occurred_at=AT, journal_id=2, comment_text="b"),
    ]
    payload = build_payload(_mail(events, kind="comment", reason="reply", event_count=2, actor_names=["Dana Reed"]))
    assert payload.event_text == "2 replies to your comment by Dana Reed"


@pytest.mark.parametrize(
    ("read", "done", "email_only", "expected"),
    [
        (False, False, False, True),
        (True, False, False, False),
        (True, True, False, False),
        (True, True, True, True),
    ],
)
def test_only_unread_rows_and_email_only_rows_want_mail(read, done, email_only, expected) -> None:
    row = Notification(
        read_at=AT if read else None,
        done_at=AT if done else None,
        data={"email_only": True} if email_only else {},
    )
    assert wants_mail(row) is expected


def test_the_email_sweeper_runs_every_minute() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["sweep-notification-emails"]
    assert entry == {"task": "specivo.tasks.notifications.sweep_notification_emails", "schedule": 60}
