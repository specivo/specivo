"""Client topic parsing and the audience rule that decides who receives a live event."""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from specivo.realtime.events import Audience
from specivo.realtime.topics import Grant, TopicError, TopicRef, audience_allows, parse_topic
from specivo.services.issue_service import IssueService
from specivo.services.private_note_access import NoteGrant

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
        note_grant=NoteGrant.ALL if private_notes else NoteGrant.OWN,
        resolved_at=NOW,
        is_agent=False,
        works_for_id=None,
        person_id=None,
        person_visibility=None,
    )


def _oracle(kind, private_after, in_after, private_before, in_before, note, private_notes, note_mine) -> bool:
    """Expected answer from ``IssueService._visible_at``, the Python form of ``_visibility_clause``."""
    if kind == "admin":
        return True
    user = SimpleNamespace(id=ME, is_anonymous=False, is_service_account=False, works_for_id=None)
    visibility = "default" if kind == "all" else "own"

    def issue(private, mine):
        return SimpleNamespace(
            is_private=private, author_id=OTHER, assigned_to_id=ME if mine else None, on_behalf_of_id=None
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
        [False, True],  # user is the assignee after
        [None, False, True],  # private before (None: no before state)
        [False, True],  # user is the assignee before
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
    expected = _oracle(
        kind, private_after, in_after, private_before, in_before, note, grant.note_grant is NoteGrant.ALL, note_mine
    )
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


# ---------------------------------------------------------------------------
# Authorship: a person's always counts, an agent's only for its current person
# ---------------------------------------------------------------------------

PERSON = 20
NEXT_PERSON = 21


def _agent_grant(visibility: str, works_for_id: int | None) -> Grant:
    return replace(_grant(visibility, False), is_agent=True, works_for_id=works_for_id)


@pytest.mark.parametrize("kind", ["all", "own"])
def test_a_persons_authorship_counts_whoever_the_issue_was_created_for(kind):
    audience = Audience(project_id=PROJECT, is_private=True, authored_by=(ME, None))
    assert audience_allows(_grant(kind, False), ME, audience) is True


@pytest.mark.parametrize("kind", ["all", "own"])
@pytest.mark.parametrize(
    ("works_for_id", "created_for", "expected"),
    [
        (PERSON, PERSON, True),  # created for the person it works for now
        (NEXT_PERSON, PERSON, False),  # moved to another person
        (PERSON, None, False),  # created for nobody: does not count for a person's agent
        (None, None, True),  # autonomous, created autonomously
        (None, PERSON, False),  # made autonomous after working for a person
    ],
)
def test_an_agents_authorship_counts_only_for_the_person_it_works_for_now(kind, works_for_id, created_for, expected):
    audience = Audience(project_id=PROJECT, is_private=True, authored_by=(ME, created_for))
    assert audience_allows(_agent_grant(kind, works_for_id), ME, audience) is expected


def test_a_moved_agent_still_gets_the_events_of_an_issue_assigned_to_it():
    audience = Audience(project_id=PROJECT, is_private=True, user_ids=[ME], authored_by=(ME, PERSON))
    assert audience_allows(_agent_grant("own", NEXT_PERSON), ME, audience) is True


def test_a_moved_agent_gets_the_last_event_of_an_issue_it_authored_before_a_change():
    """The state before the change counts with its own authorship, as the state after does."""
    audience = Audience(
        project_id=PROJECT,
        is_private=True,
        was_private=True,
        user_ids=[],
        was_user_ids=[],
        authored_by=(OTHER, PERSON),
        was_authored_by=(ME, NEXT_PERSON),
    )
    assert audience_allows(_agent_grant("own", NEXT_PERSON), ME, audience) is True
    assert audience_allows(_agent_grant("own", PERSON), ME, audience) is False


async def test_the_grant_records_whether_the_user_is_an_agent_and_whom_it_works_for(monkeypatch):
    from specivo.realtime import topics
    from specivo.services import private_note_access
    from specivo.services.issue_service import IssueService

    async def best(*_args):
        return "own"

    async def notes(*_args):
        return NoteGrant.PUBLIC

    async def yes(*_args):
        return True

    async def no(*_args):
        return False

    from specivo.services import acting_principal, issue_read_rule

    monkeypatch.setattr(IssueService, "_get_best_visibility", best)
    monkeypatch.setattr(private_note_access, "project_grant", notes)
    monkeypatch.setattr(issue_read_rule, "module_on", yes)
    monkeypatch.setattr(acting_principal, "account_holds_admin", no)
    agent = SimpleNamespace(id=ME, is_admin=False, is_service_account=True, works_for_id=PERSON)
    project = SimpleNamespace(id=PROJECT, deleting_at=None)
    grant = await topics._grant_for(None, agent, project, "project:3")  # type: ignore[arg-type]
    assert grant is not None and (grant.is_agent, grant.works_for_id) == (True, PERSON)


@pytest.mark.parametrize("kind", ["all", "own"])
@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("author", [ME, OTHER])
@pytest.mark.parametrize("created_for", [None, PERSON, NEXT_PERSON, ME])
@pytest.mark.parametrize(
    ("is_agent", "works_for_id"), [(False, None), (True, PERSON), (True, NEXT_PERSON), (True, None)]
)
def test_authorship_in_the_audience_matches_issue_visibility(
    kind, private, author, created_for, is_agent, works_for_id
):
    """``audience_allows`` and ``IssueService._visible_at`` agree for every author, person and reader."""
    issue = SimpleNamespace(is_private=private, author_id=author, assigned_to_id=None, on_behalf_of_id=created_for)
    user = SimpleNamespace(id=ME, is_anonymous=False, is_service_account=is_agent, works_for_id=works_for_id)
    expected = IssueService._visible_at(issue, user, "default" if kind == "all" else "own")  # type: ignore[arg-type]
    audience = Audience(
        project_id=PROJECT, is_private=private, user_ids=[created_for], authored_by=(author, created_for)
    )
    grant = replace(_grant(kind, False), is_agent=is_agent, works_for_id=works_for_id)
    assert audience_allows(grant, ME, audience) is expected


@pytest.mark.parametrize(
    ("person_visibility", "is_private", "user_ids", "authored_by", "expected"),
    [
        # Assigned to the agent: the agent's own, not its person's.
        ("all", True, (ME,), (OTHER, None), False),
        ("own", False, (ME,), (OTHER, None), False),
        # Created by the agent for its person: both own it.
        ("all", True, (PERSON,), (ME, PERSON), True),
        ("own", True, (PERSON,), (ME, PERSON), True),
        # The person sees other people's private issues.
        ("all_with_private", True, (ME,), (OTHER, None), True),
    ],
)
def test_a_bound_agent_needs_its_persons_grant_too(person_visibility, is_private, user_ids, authored_by, expected):
    grant = replace(_agent_grant("all", PERSON), person_id=PERSON, person_visibility=person_visibility)
    audience = Audience(project_id=PROJECT, is_private=is_private, user_ids=user_ids, authored_by=authored_by)
    assert audience_allows(grant, ME, audience) is expected
