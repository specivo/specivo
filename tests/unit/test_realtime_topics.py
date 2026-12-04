"""Client topic parsing and the audience rule that decides who receives a live event."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from specivo.realtime.events import Audience
from specivo.realtime.topics import Grant, TopicError, TopicRef, audience_allows, parse_topic
from specivo.services.issue_service import IssueService

pytestmark = pytest.mark.unit

ME = 7
OTHER = 8
PROJECT = 3
NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


class TestParseTopic:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("project:ACME", TopicRef("project", "ACME")),
            ("project:acme", TopicRef("project", "ACME")),
            ("project:A1", TopicRef("project", "A1")),
            ("issue:ACME-12", TopicRef("issue", "ACME-12")),
            ("issue:acme-1", TopicRef("issue", "ACME-1")),
        ],
    )
    def test_valid(self, raw, expected):
        assert parse_topic(raw) == expected
        assert parse_topic(raw).name == f"{expected.kind}:{expected.key}"

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            12,
            "",
            "project",
            "project:",
            "project:A",
            "project:1ACME",
            "project:AC-ME",
            "project:12",
            "issue:ACME",
            "issue:ACME-0",
            "issue:ACME-01",
            "issue:ACME--1",
            "issue:12",
            "issue:ACME-99999999999",
            "user:7",
            "wiki:ACME",
            "PROJECT:ACME",
            "project:" + "A" * 300,
        ],
    )
    def test_malformed(self, raw):
        with pytest.raises(TopicError):
            parse_topic(raw)


def _grant(kind: str, private_notes: bool, project_id: int = PROJECT) -> Grant:
    return Grant(
        topic=f"project:{project_id}",
        project_id=project_id,
        is_admin=kind == "admin",
        visibility="own" if kind == "own" else "all",
        private_notes=private_notes,
        resolved_at=NOW,
    )


def _oracle(kind, private_after, in_after, private_before, in_before, note, private_notes, note_mine) -> bool:
    """Expected answer from ``IssueService._visible_at``, the Python form of ``_visibility_clause``."""
    if kind == "admin":
        return True
    user = SimpleNamespace(id=ME, is_anonymous=False)
    visibility = "default" if kind == "all" else "own"

    def issue(private, mine):
        return SimpleNamespace(
            is_private=private, author_id=ME if mine else OTHER, assigned_to_id=None, on_behalf_of_id=None
        )

    states = [issue(private_after, in_after)]
    if private_before is not None:
        states.append(issue(private_before, in_before))
    visible = any(IssueService._visible_at(state, user, visibility) for state in states)
    return visible and (not note or private_notes or note_mine)


_COMBINATIONS = list(
    itertools.product(
        ["admin", "all", "own"],  # grant
        [False, True],  # private after
        [False, True],  # user is author or assignee after
        [None, False, True],  # private before (None: no before state)
        [False, True],  # user is author or assignee before
        [False, True],  # private note
        [False, True],  # grant may read private notes
        [False, True],  # user wrote the note
    )
)


@pytest.mark.parametrize(
    ("kind", "private_after", "in_after", "private_before", "in_before", "note", "private_notes", "note_mine"),
    _COMBINATIONS,
)
def test_audience_rule_matches_issue_visibility(
    kind, private_after, in_after, private_before, in_before, note, private_notes, note_mine
):
    audience = Audience(
        project_id=PROJECT,
        is_private=private_after,
        user_ids=[ME if in_after else OTHER],
        was_private=private_before,
        was_user_ids=None if private_before is None else [ME if in_before else OTHER],
        private_note=note,
        note_author_id=ME if note_mine else OTHER,
    )
    grant = _grant(kind, private_notes or kind == "admin")
    expected = _oracle(kind, private_after, in_after, private_before, in_before, note, grant.private_notes, note_mine)
    assert audience_allows(grant, ME, audience) is expected


def test_combination_table_is_complete():
    assert len(_COMBINATIONS) == 3 * 2 * 2 * 3 * 2 * 2 * 2 * 2


@pytest.mark.parametrize("kind", ["admin", "all", "own"])
def test_other_project_is_never_delivered(kind):
    audience = Audience(project_id=PROJECT + 1, user_ids=[ME])
    assert audience_allows(_grant(kind, True), ME, audience) is False


@pytest.mark.parametrize("kind", ["admin", "all", "own"])
def test_no_audience_is_project_level(kind):
    assert audience_allows(_grant(kind, False), ME, None) is True


def test_assignee_who_was_reassigned_away_still_gets_the_last_event():
    audience = Audience(project_id=PROJECT, user_ids=[OTHER], was_user_ids=[ME, OTHER], was_private=False)
    assert audience_allows(_grant("own", False), ME, audience) is True
    assert audience_allows(_grant("own", False), 99, audience) is False


def test_issue_that_became_private_reaches_former_readers_once():
    audience = Audience(project_id=PROJECT, is_private=True, was_private=False, user_ids=[OTHER], was_user_ids=[OTHER])
    assert audience_allows(_grant("all", False), ME, audience) is True


def test_grant_staleness():
    grant = _grant("all", False)
    assert not grant.is_stale(NOW + timedelta(seconds=300), 300)
    assert grant.is_stale(NOW + timedelta(seconds=301), 300)
    assert grant.expired().is_stale(NOW, 300)


@pytest.mark.parametrize("kind", ["all", "own"])
def test_the_person_an_agent_created_a_private_issue_for_receives_its_events(kind):
    """The audience of an issue names the person it was created for, so they get its events like its author."""
    from specivo.services.domain_events import IssueSnapshot, _audience

    issue = SimpleNamespace(
        project_id=PROJECT,
        is_private=True,
        author_id=OTHER,
        assigned_to_id=None,
        on_behalf_of_id=ME,
        status_id=1,
        sprint_id=None,
        description=None,
    )
    before = IssueSnapshot.of(issue)  # type: ignore[arg-type]
    audience = _audience(issue, before)  # type: ignore[arg-type]
    assert ME in audience.user_ids and ME in (audience.was_user_ids or ())
    assert audience_allows(_grant(kind, False), ME, audience) is True
    assert audience_allows(_grant(kind, False), OTHER + 1, audience) is False
