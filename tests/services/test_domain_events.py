"""Domain events: every issue change in the services queues its live event, with the right audience.

The services call ``specivo.services.domain_events`` where they change an
issue. These tests drive the services (not the functions directly, except for
the hook contract) and check the live events the ``realtime_recorder`` sees
after commit, the audience each carries, and what the notification hook is
handed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic
from specivo.realtime.publisher import BURST_LIMIT
from specivo.schemas.issue import IssueCreate, IssueUpdate
from specivo.schemas.sprint import SprintCreate
from specivo.services import domain_events
from specivo.services.domain_events import IssueEvent, IssueSnapshot
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.relation_service import RelationService
from specivo.services.sprint_service import SprintService
from specivo.services.webhook_events import suppress_webhook_events
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.lookups import DoneStatusFactory, PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_issues = IssueService()
_journals = JournalService()
_sprints = SprintService()


@dataclass
class World:
    project: Project
    other_project: Project
    tracker_id: int
    new: IssueStatus
    doing: IssueStatus
    done: IssueStatus
    actor: User
    author: User
    assignee: User


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    new = StatusFactory.build(name="DEV New", position=1, category="backlog")
    doing = StatusFactory.build(name="DEV Doing", position=2, category="active")
    done = DoneStatusFactory.build(name="DEV Done", position=3)
    db.add_all([new, doing, done])
    await db.flush()
    tracker = TrackerFactory.build(name="DEV Task", default_status_id=new.id)
    priority = PriorityFactory.build(name="DEV Normal", position=1, is_default=True)
    project = ProjectFactory.build(key="DEV", identifier="dev-events", name="Domain events")
    other = ProjectFactory.build(key="DEVB", identifier="dev-events-b", name="Domain events B")
    actor = AdminUserFactory.build(login="dev_actor", status="active")
    author = UserFactory.build(login="dev_author", status="active")
    assignee = UserFactory.build(login="dev_assignee", status="active")
    db.add_all([tracker, priority, project, other, actor, author, assignee])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name="issue_tracking") for p in (project, other)])
    # Issues are assigned only to members: the assignee in both projects, the actor where it reassigns.
    db.add_all(
        [
            Member(user_id=assignee.id, project_id=project.id),
            Member(user_id=assignee.id, project_id=other.id),
            Member(user_id=actor.id, project_id=project.id),
        ]
    )
    await db.commit()
    return World(project, other, tracker.id, new, doing, done, actor, author, assignee)


async def _issue(db: AsyncSession, w: World, *, by: User | None = None, **fields: Any) -> Issue:
    data = IssueCreate(project_key=w.project.key, tracker_id=w.tracker_id, subject="Secret subject", **fields)
    issue = await _issues.create(db, w.project, data, by or w.author)
    await db.commit()
    return issue


async def _update(db: AsyncSession, issue: Issue, user: User, **fields: Any) -> None:
    await db.refresh(issue)
    await _issues.update(db, issue, IssueUpdate(lock_version=issue.lock_version, **fields), user)
    await db.commit()


def _only(events: list[LiveEvent], event_type: str) -> LiveEvent:
    matching = [e for e in events if e.type == event_type]
    assert len(matching) == 1, [e.type for e in events]
    return matching[0]


@pytest.fixture
def hook_calls(monkeypatch: pytest.MonkeyPatch) -> list[IssueEvent]:
    """What the notification hook is handed, in order."""
    calls: list[IssueEvent] = []

    async def record(session: AsyncSession, event: IssueEvent) -> None:
        calls.append(event)

    monkeypatch.setattr(domain_events, "write_notifications", record)
    return calls


# ---------------------------------------------------------------------------
# One event per writer path
# ---------------------------------------------------------------------------


class TestCreated:
    async def test_created_on_project_topic_with_audience(self, db_session, w, realtime_recorder, hook_calls):
        issue = await _issue(db_session, w, assigned_to_id=w.assignee.id)
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_CREATED)

        assert event.topics == (project_topic(w.project.id),)
        assert event.payload == {
            "issue_id": issue.id,
            "issue_ref": issue.display_key,
            "status_id": w.new.id,
            "sprint_id": None,
            "actor_id": w.author.id,
        }
        assert event.audience == Audience(
            project_id=w.project.id, is_private=False, user_ids=(w.assignee.id,), authored_by=(w.author.id, None)
        )
        assert event.audience.was_user_ids is None and event.audience.was_private is None
        assert [c.kind for c in hook_calls] == ["created"]
        assert hook_calls[0].issue is issue and hook_calls[0].actor is w.author

    async def test_rolled_back_create_publishes_nothing(self, db_session, w, realtime_recorder):
        data = IssueCreate(project_key=w.project.key, tracker_id=w.tracker_id, subject="Gone")
        await _issues.create(db_session, w.project, data, w.author)
        await db_session.rollback()
        await db_session.commit()
        assert realtime_recorder.flush() == []

    async def test_suppressed_session_emits_nothing(self, db_session, w, realtime_recorder, hook_calls):
        suppress_webhook_events(db_session)
        issue = await _issue(db_session, w)
        await _update(db_session, issue, w.actor, status_id=w.doing.id)
        await _journals.add_comment(db_session, issue, w.actor, "Quiet @dev_assignee")
        await db_session.commit()
        assert realtime_recorder.flush() == []
        assert hook_calls == []


class TestUpdated:
    async def test_status_change(self, db_session, w, realtime_recorder, hook_calls):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()
        hook_calls.clear()

        await _update(db_session, issue, w.actor, status_id=w.doing.id)
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED)

        assert event.topics == (project_topic(w.project.id), issue_topic(issue.id))
        assert event.payload["changed"] == ["status_id"]
        assert event.payload["status"] == {"from": w.new.id, "to": w.doing.id}
        assert "sprint" not in event.payload
        assert event.payload["actor_id"] == w.actor.id
        assert isinstance(event.payload["journal_id"], int)
        assert event.audience is not None
        assert event.audience.was_private is False
        assert event.audience.was_user_ids == ()
        assert event.audience.was_authored_by == (w.author.id, None)

        (call,) = hook_calls
        assert call.kind == "updated"
        assert call.journal is not None and call.journal.id == event.payload["journal_id"]
        assert call.before == IssueSnapshot(w.project.id, False, w.author.id, None, w.new.id, None)
        assert call.changes == (("attr", "status_id", str(w.new.id), str(w.doing.id)),)

    async def test_sprint_change_carries_from_and_to(self, db_session, w, realtime_recorder):
        sprint = await _sprints.create(db_session, w.project, SprintCreate(name="DEV Sprint"))
        issue = await _issue(db_session, w)
        realtime_recorder.flush()

        await _update(db_session, issue, w.actor, sprint_id=sprint.id, priority_id=issue.priority_id)
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED)
        assert event.payload["changed"] == ["sprint_id"]
        assert event.payload["sprint"] == {"from": None, "to": sprint.id}

    async def test_no_change_no_event(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()
        await _update(db_session, issue, w.actor, subject=issue.subject)
        assert realtime_recorder.flush() == []


class TestCommented:
    async def test_comment_goes_to_the_issue_topic_only(self, db_session, w, realtime_recorder, hook_calls):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()
        hook_calls.clear()

        journal = await _journals.add_comment(
            db_session, issue, w.actor, "Ask @dev_assignee and @dev_actor and @nobody_here"
        )
        await db_session.commit()
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_COMMENTED)

        assert event.topics == (issue_topic(issue.id),)
        assert event.payload == {
            "issue_id": issue.id,
            "issue_ref": issue.display_key,
            "journal_id": journal.id,
            "actor_id": w.actor.id,
        }
        assert event.audience is not None and event.audience.private_note is False
        assert event.audience.note_author_id is None
        (call,) = hook_calls
        assert call.kind == "commented"
        # The actor's own mention and an unknown login are left out.
        assert call.mentioned_user_ids == (w.assignee.id,)


class TestDeleted:
    async def test_deleted(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w, assigned_to_id=w.assignee.id)
        realtime_recorder.flush()
        issue_id, ref = issue.id, issue.display_key

        await _issues.delete(db_session, issue, actor=w.actor)
        await db_session.commit()
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_DELETED)
        assert event.topics == (project_topic(w.project.id), issue_topic(issue_id))
        assert event.payload == {"issue_id": issue_id, "issue_ref": ref, "actor_id": w.actor.id}
        assert event.audience is not None and event.audience.user_ids == (w.assignee.id,)
        assert event.audience.authored_by == (w.author.id, None)


class TestMoved:
    async def test_published_once_per_project_with_its_own_audience(self, db_session, w, realtime_recorder, hook_calls):
        issue = await _issue(db_session, w, by=w.actor, is_private=True)
        old_ref = issue.display_key
        realtime_recorder.flush()
        hook_calls.clear()

        await _issues.move(db_session, issue, w.other_project, w.actor)
        await db_session.commit()
        events = realtime_recorder.flush()

        assert [e.type for e in events] == [MessageType.ISSUE_MOVED, MessageType.ISSUE_MOVED]
        old, new = events
        assert old.topics == (project_topic(w.project.id), issue_topic(issue.id))
        assert new.topics == (project_topic(w.other_project.id), issue_topic(issue.id))
        assert old.audience is not None and old.audience.project_id == w.project.id
        assert new.audience is not None and new.audience.project_id == w.other_project.id
        assert old.audience.is_private and new.audience.is_private
        # Each side learns only what it could already see.
        assert old.payload == {"issue_id": issue.id, "from_project_id": w.project.id, "actor_id": w.actor.id}
        assert new.payload == {
            "issue_id": issue.id,
            "issue_ref": issue.display_key,
            "to_project_id": w.other_project.id,
            "actor_id": w.actor.id,
        }
        assert issue.display_key != old_ref
        assert w.other_project.key not in repr(old.to_channel_message())
        assert old_ref not in repr(new.to_channel_message())
        assert [c.kind for c in hook_calls] == ["moved"]
        assert hook_calls[0].before is not None and hook_calls[0].before.project_id == w.project.id


class TestHistoryEntries:
    async def test_relation_announced_on_both_issues(self, db_session, w, realtime_recorder):
        a = await _issue(db_session, w)
        b = await _issue(db_session, w)
        realtime_recorder.flush()

        await RelationService().create(db_session, a, b, "blocks", actor=w.actor)
        await db_session.commit()
        events = [e for e in realtime_recorder.flush() if e.type == MessageType.ISSUE_UPDATED]
        assert {e.payload["issue_id"] for e in events} == {a.id, b.id}
        assert all(e.payload["changed"] == ["relation"] for e in events)

    async def test_file_with_an_announced_entry_is_not_announced_twice(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()

        journal = await _journals.add_comment(db_session, issue, w.actor, "See the file")
        await _journals.record_attachment_added(db_session, issue, w.actor, 1, "a.txt", journal)
        await db_session.commit()
        assert [e.type for e in realtime_recorder.flush()] == [MessageType.ISSUE_COMMENTED]

        # A later transaction adding a file to the same entry is news again.
        # (The payload of the comment above holds no "changed" list to extend.)
        await _journals.record_attachment_added(db_session, issue, w.actor, 2, "b.txt", journal)
        await db_session.commit()
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED)
        assert event.payload["changed"] == ["attachment"]

    async def test_files_sent_with_an_edit_join_its_changed(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()

        await db_session.refresh(issue)
        _updated, journal = await _issues.update_with_journal(
            db_session, issue, IssueUpdate(lock_version=issue.lock_version, done_ratio=50), w.actor
        )
        assert journal is not None
        await _journals.record_attachment_added(db_session, issue, w.actor, 1, "a.txt", journal)
        await _journals.record_attachment_added(db_session, issue, w.actor, 2, "b.txt", journal)
        await db_session.commit()

        event = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED)
        assert event.payload["changed"] == ["done_ratio", "attachment"]


# ---------------------------------------------------------------------------
# Query cost
# ---------------------------------------------------------------------------


class TestQueryCost:
    async def _complete_counting(self, db: AsyncSession, w: World, name: str, issues: int) -> list[str]:
        sprint = await _sprints.create(db, w.project, SprintCreate(name=name))
        for _ in range(issues):
            await _issue(db, w, sprint_id=sprint.id)
        await _sprints.start_sprint(db, sprint, w.actor)
        await db.commit()

        with recorded_statements(db) as statements:
            await _sprints.complete_sprint(db, sprint, w.actor)
            await db.commit()
        return statements

    async def test_sprint_completion_reads_no_journal_details(self, db_session, w, realtime_recorder):
        statements = await self._complete_counting(db_session, w, "DEV Cost", 4)
        reads = [s for s in statements if s.lstrip().upper().startswith("SELECT") and "journal_details" in s]
        assert reads == []

    async def test_domain_events_add_no_statement_per_issue(
        self, db_session, w, realtime_recorder, monkeypatch: pytest.MonkeyPatch
    ):
        async def nothing(*args: Any, **kwargs: Any) -> None:
            return None

        # The notification writer's own cost is per event and does not grow with
        # recipients (see test_notification_writer); this measures webhooks and live events.
        monkeypatch.setattr(domain_events, "write_notifications", nothing)
        with_events = len(await self._complete_counting(db_session, w, "DEV With", 6))

        monkeypatch.setattr(domain_events, "issue_updated", nothing)
        without = len(await self._complete_counting(db_session, w, "DEV Without", 6))
        # At most the webhook subscription lookup on a cold cache; nothing per issue.
        assert with_events - without <= 1, (with_events, without)


# ---------------------------------------------------------------------------
# Audiences
# ---------------------------------------------------------------------------


class TestAudiences:
    async def test_public_issue(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()
        await _update(db_session, issue, w.actor, done_ratio=10)
        audience = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED).audience
        assert audience == Audience(
            project_id=w.project.id,
            is_private=False,
            was_private=False,
            user_ids=(),
            was_user_ids=(),
            authored_by=(w.author.id, None),
            was_authored_by=(w.author.id, None),
        )

    async def test_private_issue(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w, by=w.actor, is_private=True, assigned_to_id=w.assignee.id)
        realtime_recorder.flush()
        await _update(db_session, issue, w.actor, done_ratio=10)
        audience = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED).audience
        assert audience is not None
        assert audience.is_private is True and audience.was_private is True
        assert audience.user_ids == (w.assignee.id,) and audience.authored_by == (w.actor.id, None)

    async def test_issue_that_becomes_private(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()
        await _update(db_session, issue, w.actor, is_private=True)
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED)
        assert event.payload["changed"] == ["is_private"]
        assert event.audience is not None
        assert event.audience.is_private is True and event.audience.was_private is False

    async def test_reassignment(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w, assigned_to_id=w.assignee.id)
        realtime_recorder.flush()
        await _update(db_session, issue, w.actor, assigned_to_id=w.actor.id)
        audience = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED).audience
        assert audience is not None
        assert audience.user_ids == (w.actor.id,) and audience.was_user_ids == (w.assignee.id,)
        assert audience.authored_by == audience.was_authored_by == (w.author.id, None)

    async def test_private_note(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w)
        realtime_recorder.flush()
        # No service writes a private note yet; the journal is marked private and announced directly.
        journal = await _journals.add_comment(db_session, issue, w.assignee, "Internal")
        journal.is_private = True
        await domain_events.issue_commented(db_session, issue, journal, w.assignee)
        await db_session.commit()
        public, private = (e.audience for e in realtime_recorder.flush())
        assert public is not None and public.private_note is False
        audience = private
        assert audience is not None
        assert audience.private_note is True and audience.note_author_id == w.assignee.id

    async def test_move_between_projects(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w, assigned_to_id=w.assignee.id)
        realtime_recorder.flush()
        await _issues.move(db_session, issue, w.other_project, w.actor)
        await db_session.commit()
        old, new = (e.audience for e in realtime_recorder.flush())
        assert old is not None and new is not None
        assert (old.project_id, new.project_id) == (w.project.id, w.other_project.id)
        assert old.user_ids == new.user_ids == (w.assignee.id,)
        assert old.authored_by == new.authored_by == (w.author.id, None)


# ---------------------------------------------------------------------------
# Bursts and content
# ---------------------------------------------------------------------------


class TestSprintCompletion:
    async def test_more_than_the_burst_limit_collapse_into_project_changed(self, db_session, w, realtime_recorder):
        sprint = await _sprints.create(db_session, w.project, SprintCreate(name="DEV Big"))
        for _ in range(BURST_LIMIT + 1):
            await _issue(db_session, w, sprint_id=sprint.id)
        await _sprints.start_sprint(db_session, sprint, w.actor)
        await db_session.commit()
        realtime_recorder.flush()

        await _sprints.complete_sprint(db_session, sprint, w.actor)
        await db_session.commit()
        events = realtime_recorder.flush()

        project_events = [e for e in events if project_topic(w.project.id) in e.topics]
        assert len(project_events) == 1
        assert project_events[0].type == MessageType.PROJECT_CHANGED
        assert project_events[0].payload == {"project_id": w.project.id, "count": BURST_LIMIT + 1}
        # Each issue page still hears about its own issue.
        updated = [e for e in events if e.type == MessageType.ISSUE_UPDATED]
        assert len(updated) == BURST_LIMIT + 1
        assert all(e.payload["sprint"] == {"from": sprint.id, "to": None} for e in updated)

    async def test_a_small_completion_sends_each_update(self, db_session, w, realtime_recorder):
        sprint = await _sprints.create(db_session, w.project, SprintCreate(name="DEV Small"))
        issue = await _issue(db_session, w, sprint_id=sprint.id)
        await _sprints.start_sprint(db_session, sprint, w.actor)
        await db_session.commit()
        realtime_recorder.flush()

        await _sprints.complete_sprint(db_session, sprint, w.actor)
        await db_session.commit()
        event = _only(realtime_recorder.flush(), MessageType.ISSUE_UPDATED)
        assert event.payload["issue_id"] == issue.id
        assert event.topics == (project_topic(w.project.id), issue_topic(issue.id))


class TestPayloadsHoldNoContent:
    async def test_no_subject_text_or_name_in_any_payload(self, db_session, w, realtime_recorder):
        issue = await _issue(db_session, w, description="Secret description")
        await _update(db_session, issue, w.actor, subject="Another secret subject", description="More secret text")
        await _journals.add_comment(db_session, issue, w.actor, "Secret comment for @dev_author")
        await _issues.move(db_session, issue, w.other_project, w.actor)
        await db_session.commit()
        await _issues.delete(db_session, issue, actor=w.actor)
        await db_session.commit()

        events = realtime_recorder.flush()
        assert {e.type for e in events} == {
            MessageType.ISSUE_CREATED,
            MessageType.ISSUE_UPDATED,
            MessageType.ISSUE_COMMENTED,
            MessageType.ISSUE_MOVED,
            MessageType.ISSUE_DELETED,
        }
        names = {w.actor.login, w.actor.display_name, w.author.login, w.author.display_name}
        for event in events:
            text = repr(event.to_channel_message())
            assert "ecret" not in text
            for name in names:
                assert name not in text
