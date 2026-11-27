"""The notification writer: who gets a row for which domain event, and how rows merge.

A private project whose members hold ``view_issues`` (visibility ``all``) and
``view_private_notes`` only where named. One issue written by ``author``,
assigned to ``assignee`` and watched by ``author``, ``assignee`` and
``watcher``. ``mentioned`` is a member who does not watch; ``outsider`` has
no membership; ``agent`` is a service account that is a member.

Most tests call the hook (``write_for_event``) with a hand-made event; the
service paths are covered at the end and in the integration tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.project import EnabledModule, Project
from specivo.models.reaction import Mention
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.realtime.envelope import MessageType
from specivo.services import notification_mail
from specivo.services.domain_events import IssueEvent, IssueSnapshot
from specivo.services.journal_service import JournalService
from specivo.services.notification_store import NotificationStore
from specivo.services.notification_writer import write_for_event
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

NAMES = ("actor", "author", "assignee", "watcher", "mentioned", "outsider", "reader", "agent", "other")


@dataclass
class World:
    project: Project
    role: Role
    users: dict[str, User]
    lookups: dict[str, int]
    issue: Issue

    def id(self, name: str) -> int:
        return self.users[name].id

    def ids(self, *names: str) -> set[int]:
        return {self.users[n].id for n in names}


async def _member(db: AsyncSession, project: Project, user: User, role: Role) -> None:
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="NWR Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="NWR Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="NWR Normal")
    project = ProjectFactory.build(key="NWR", identifier="nwr", is_public=False)
    role = Role(
        name="NWR Developer",
        permissions=["view_issues", "edit_issues", "add_issue_notes"],
        builtin=0,
        issues_visibility="all",
    )
    db.add_all([tracker, priority, project, role])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    users: dict[str, User] = {}
    for name in NAMES:
        factory = ServiceAccountFactory if name == "agent" else UserFactory
        users[name] = factory.build(login=f"nwr_{name}", status="active", email=f"nwr_{name}@example.com")
        db.add(users[name])
    await db.flush()
    for name in NAMES:
        if name != "outsider":
            await _member(db, project, users[name], role)
    lookups = {"tracker_id": tracker.id, "status_id": status.id, "priority_id": priority.id}
    issue: Issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        subject="NWR subject",
        author_id=users["author"].id,
        assigned_to_id=users["assignee"].id,
        **lookups,
    )
    db.add(issue)
    await db.flush()
    for name in ("author", "assignee", "watcher"):
        db.add(Watcher(issue_id=issue.id, user_id=users[name].id))
    await db.commit()
    clear_role_cache(db)
    return World(project, role, users, lookups, issue)


async def _journal(db: AsyncSession, w: World, by: str, notes: str | None = "NWR note", **fields: Any) -> Journal:
    seq = int(
        await db.scalar(select(func.coalesce(func.max(Journal.sequence), 0)).where(Journal.issue_id == w.issue.id))
    )
    journal = Journal(
        issue_id=w.issue.id,
        project_id=w.project.id,
        user_id=w.id(by),
        notes=notes,
        sequence=seq + 1,
        **fields,
    )
    db.add(journal)
    await db.flush()
    return journal


async def _comment(db: AsyncSession, w: World, by: str = "actor", mentioned: tuple[str, ...] = (), **fields: Any):
    journal = await _journal(db, w, by, **fields)
    event_ = IssueEvent(
        "commented", w.issue, w.users[by], journal, mentioned_user_ids=tuple(w.id(n) for n in mentioned)
    )
    await write_for_event(db, event_)
    return journal


async def _update(db: AsyncSession, w: World, *changes: tuple[str, str | None, str | None], by: str = "actor"):
    journal = await _journal(db, w, by, notes=None)
    details = tuple(("attr", key, old, new) for key, old, new in changes)
    await write_for_event(db, IssueEvent("updated", w.issue, w.users[by], journal, IssueSnapshot.of(w.issue), details))
    return journal


async def _rows(db: AsyncSession, w: World) -> list[Notification]:
    result = await db.execute(
        select(Notification)
        .where(Notification.issue_id == w.issue.id)
        .order_by(Notification.user_id, Notification.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _who(db: AsyncSession, w: World) -> dict[int, tuple[str, str]]:
    return {r.user_id: (r.kind, r.reason) for r in await _rows(db, w)}


def _by_name(w: World, who: dict[int, tuple[str, str]]) -> dict[str, tuple[str, str]]:
    names = {u.id: n for n, u in w.users.items()}
    return {names[uid]: value for uid, value in who.items()}


# ---------------------------------------------------------------------------
# Who gets what
# ---------------------------------------------------------------------------


async def test_created_notifies_the_assignee_and_the_people_mentioned_in_the_description(db_session, w):
    w.issue.description = "NWR see @nwr_mentioned and @nwr_outsider and @nwr_nobody"
    await write_for_event(db_session, IssueEvent("created", w.issue, w.users["author"]))

    assert _by_name(w, await _who(db_session, w)) == {
        "assignee": ("assignment", "assigned"),
        "mentioned": ("mention", "mentioned"),
    }


async def test_created_does_not_notify_an_author_who_assigned_themselves(db_session, w):
    w.issue.assigned_to_id = w.id("author")
    await write_for_event(db_session, IssueEvent("created", w.issue, w.users["actor"]))

    assert await _who(db_session, w) == {}


async def test_a_new_assignee_gets_an_assignment_and_the_watchers_an_issue_change(db_session, w):
    old = w.id("assignee")
    w.issue.assigned_to_id = w.id("other")
    await _update(db_session, w, ("assigned_to_id", str(old), str(w.id("other"))))

    assert _by_name(w, await _who(db_session, w)) == {
        "other": ("assignment", "assigned"),
        "author": ("issue_change", "author"),
        "assignee": ("issue_change", "watching"),
        "watcher": ("issue_change", "watching"),
    }


async def test_a_status_change_reaches_watchers_and_the_assignee_and_lists_every_field(db_session, w):
    await _update(db_session, w, ("status_id", "1", "2"), ("priority_id", "3", "4"), ("subject", "Old", "New"))

    rows = await _rows(db_session, w)
    assert _by_name(w, {r.user_id: (r.kind, r.reason) for r in rows}) == {
        "author": ("status_change", "author"),
        "assignee": ("status_change", "assigned"),
        "watcher": ("status_change", "watching"),
    }
    # One row per user, whose changes list all the fields; text fields keep no values.
    assert rows[0].data["events"][0]["changes"] == [
        {"field": "status_id", "old": "1", "new": "2"},
        {"field": "priority_id", "old": "3", "new": "4"},
        {"field": "subject", "old": None, "new": None},
    ]


async def test_an_assignee_who_does_not_watch_still_hears_about_changes(db_session, w):
    await db_session.execute(
        Watcher.__table__.delete().where(Watcher.issue_id == w.issue.id, Watcher.user_id == w.id("assignee"))
    )
    await _update(db_session, w, ("priority_id", "3", "4"))

    assert _by_name(w, await _who(db_session, w))["assignee"] == ("issue_change", "assigned")


async def test_new_mentions_in_a_changed_description_are_notified_once(db_session, w):
    mentions = await _edit_description(db_session, w, "NWR ask @nwr_reader", "NWR ask @nwr_reader and @nwr_mentioned")

    assert mentions == {"mentioned": ("mention", "mentioned")}  # reader was mentioned before the change
    assert _by_name(w, await _who(db_session, w))["watcher"] == ("issue_change", "watching")


async def test_notes_alone_on_an_update_notify_like_a_comment(db_session, w):
    journal = await _journal(db_session, w, "actor", notes="NWR note on edit for @nwr_mentioned")
    await write_for_event(
        db_session, IssueEvent("updated", w.issue, w.users["actor"], journal, IssueSnapshot.of(w.issue), ())
    )

    assert _by_name(w, await _who(db_session, w)) == {
        "author": ("comment", "author"),
        "assignee": ("comment", "assigned"),
        "watcher": ("comment", "watching"),
        "mentioned": ("mention", "mentioned"),
    }


async def test_a_comment_reaches_mentioned_users_the_assignee_and_the_watchers_once_each(db_session, w):
    await _comment(db_session, w, mentioned=("mentioned", "watcher", "outsider"))

    assert _by_name(w, await _who(db_session, w)) == {
        "mentioned": ("mention", "mentioned"),
        "watcher": ("mention", "mentioned"),  # mentioned and watching: one row, the mention
        "author": ("comment", "author"),
        "assignee": ("comment", "assigned"),
    }
    assert len(await _rows(db_session, w)) == 4


async def test_a_reply_reaches_the_author_of_the_parent_comment(db_session, w):
    parent = await _journal(db_session, w, "reader", notes="NWR question")
    await _comment(db_session, w, reply_to_id=parent.id)

    assert _by_name(w, await _who(db_session, w))["reader"] == ("comment", "reply")


async def test_a_reply_outranks_being_the_assignee(db_session, w):
    parent = await _journal(db_session, w, "assignee", notes="NWR question")
    await _comment(db_session, w, reply_to_id=parent.id)

    assert _by_name(w, await _who(db_session, w))["assignee"] == ("comment", "reply")


@pytest.mark.parametrize("kind", ["deleted", "moved"])
async def test_deletes_and_moves_notify_nobody(db_session, w, kind):
    await write_for_event(db_session, IssueEvent(kind, w.issue, w.users["actor"], None, IssueSnapshot.of(w.issue)))

    assert await _who(db_session, w) == {}


# ---------------------------------------------------------------------------
# Actor and visibility
# ---------------------------------------------------------------------------


async def test_the_actor_never_gets_a_row(db_session, w):
    await _comment(db_session, w, by="watcher", mentioned=("watcher",))

    assert w.id("watcher") not in await _who(db_session, w)


async def test_a_user_who_cannot_see_the_issue_gets_no_row(db_session, w):
    db_session.add(Watcher(issue_id=w.issue.id, user_id=w.id("outsider")))
    await db_session.flush()
    w.issue.is_private = True
    await db_session.flush()

    await _comment(db_session, w, mentioned=("mentioned", "outsider"))

    # Private: only the author and the assignee see it among members with visibility 'all'.
    assert set(_by_name(w, await _who(db_session, w))) == {"author", "assignee"}


async def test_a_private_note_reaches_only_its_permitted_readers(db_session, w):
    readers = Role(
        name="NWR Private readers",
        permissions=["view_issues", "view_private_notes"],
        builtin=0,
        issues_visibility="all",
    )
    db_session.add(readers)
    await db_session.flush()
    member_id = await db_session.scalar(
        select(Member.id).where(Member.project_id == w.project.id, Member.user_id == w.id("watcher"))
    )
    db_session.add(MemberRole(member_id=member_id, role_id=readers.id))
    await db_session.flush()
    clear_role_cache(db_session)

    await _comment(db_session, w, by="assignee", mentioned=("mentioned",), is_private=True)

    assert set(_by_name(w, await _who(db_session, w))) == {"watcher"}


# ---------------------------------------------------------------------------
# Grouping
# ---------------------------------------------------------------------------


async def test_three_comments_while_unread_merge_into_one_row(db_session, w):
    journals = [await _comment(db_session, w, by=by) for by in ("actor", "other", "actor")]

    rows = [r for r in await _rows(db_session, w) if r.user_id == w.id("watcher")]
    assert len(rows) == 1
    [row] = rows
    assert row.event_count == 3
    assert row.journal_id == journals[-1].id
    assert [e["journal_id"] for e in row.data["events"]] == [j.id for j in journals]
    assert row.data["actor_ids"] == [w.id("actor"), w.id("other")]


async def test_after_the_row_is_read_the_next_comment_starts_a_new_row(db_session, w):
    await _comment(db_session, w)
    [first] = [r for r in await _rows(db_session, w) if r.user_id == w.id("watcher")]
    await NotificationStore().mark_read(db_session, w.id("watcher"), [first.id])

    await _comment(db_session, w)

    rows = [r for r in await _rows(db_session, w) if r.user_id == w.id("watcher")]
    assert [(r.event_count, r.read_at is None) for r in rows] == [(1, False), (1, True)]


async def test_kinds_never_merge(db_session, w):
    await _comment(db_session, w)
    await _update(db_session, w, ("status_id", "1", "2"))

    kinds = sorted(r.kind for r in await _rows(db_session, w) if r.user_id == w.id("watcher"))
    assert kinds == ["comment", "status_change"]


async def test_a_reply_merging_into_a_comment_row_keeps_the_stronger_reason(db_session, w):
    await _comment(db_session, w)  # reader is not a watcher: nothing yet
    db_session.add(Watcher(issue_id=w.issue.id, user_id=w.id("reader")))
    await db_session.flush()
    await _comment(db_session, w)
    parent = await _journal(db_session, w, "reader", notes="NWR question")
    await _comment(db_session, w, reply_to_id=parent.id)
    await _comment(db_session, w)

    [row] = [r for r in await _rows(db_session, w) if r.user_id == w.id("reader")]
    assert (row.kind, row.reason, row.event_count) == ("comment", "reply", 3)


async def test_the_writer_publishes_created_then_updated(db_session, w, realtime_recorder):
    await _comment(db_session, w)
    await _comment(db_session, w)
    await db_session.commit()

    events = [e for e in realtime_recorder.flush() if e.type == MessageType.NOTIFICATION_CHANGED]
    mine = [e.payload for e in events if e.topics == (f"user:{w.id('watcher')}",)]
    [row] = [r for r in await _rows(db_session, w) if r.user_id == w.id("watcher")]
    assert mine == [
        {"reason": "created", "notification_id": row.id},
        {"reason": "updated", "notification_id": row.id},
    ]


async def test_a_rollback_leaves_no_rows_and_publishes_nothing(db_session, w, realtime_recorder):
    issue_id = w.issue.id
    undo = _install_email_channel()
    try:
        with patch("specivo.tasks.notifications.send_notification_email.delay") as delay:
            await _comment(db_session, w, mentioned=("mentioned",))
            assert await _rows(db_session, w)
            await db_session.rollback()
            await db_session.commit()
    finally:
        undo()

    left = await db_session.scalar(
        select(func.count()).select_from(Notification).where(Notification.issue_id == issue_id)
    )
    assert left == 0
    assert [e for e in realtime_recorder.flush() if e.type == MessageType.NOTIFICATION_CHANGED] == []
    delay.assert_not_called()


# ---------------------------------------------------------------------------
# Preferences, e-mail and agent activity
# ---------------------------------------------------------------------------


async def test_email_due_now_for_direct_rows_and_after_the_delay_for_the_rest(db_session, w):
    w.users["watcher"].preferences = {"notifications": {"email_delay_minutes": 5}}
    await db_session.flush()
    now = utcnow()
    with patch("specivo.services.notification_writer.utcnow", return_value=now):
        await _comment(db_session, w, mentioned=("mentioned",))

    rows = {r.user_id: r for r in await _rows(db_session, w)}
    assert rows[w.id("mentioned")].email_due_at == now
    assert rows[w.id("watcher")].email_due_at == now + timedelta(minutes=5)
    assert rows[w.id("author")].email_due_at == now + timedelta(minutes=10)


async def test_changes_are_not_mailed_by_default(db_session, w):
    await _update(db_session, w, ("status_id", "1", "2"))

    assert {r.email_due_at for r in await _rows(db_session, w)} == {None}


async def test_a_merge_keeps_the_earlier_pending_mail(db_session, w):
    first = utcnow()
    with patch("specivo.services.notification_writer.utcnow", return_value=first):
        await _comment(db_session, w)
    with patch("specivo.services.notification_writer.utcnow", return_value=first + timedelta(minutes=3)):
        await _comment(db_session, w)

    [row] = [r for r in await _rows(db_session, w) if r.user_id == w.id("watcher")]
    assert row.email_due_at == first + timedelta(minutes=10)
    assert row.last_event_at == first + timedelta(minutes=3)


async def test_project_preference_wins_over_global_over_default(db_session, w):
    db_session.add_all(
        [
            NotificationPreference(user_id=w.id("watcher"), project_id=None, category="comments", in_app=False),
            NotificationPreference(user_id=w.id("author"), project_id=None, category="comments", in_app=False),
            NotificationPreference(
                user_id=w.id("author"), project_id=w.project.id, category="comments", in_app=True, email=False
            ),
            NotificationPreference(
                user_id=w.id("assignee"), project_id=None, category="comments", in_app=False, email=False
            ),
        ]
    )
    await db_session.flush()

    await _comment(db_session, w)

    rows = {r.user_id: r for r in await _rows(db_session, w)}
    # In-app off, e-mail on: the row exists for the mail but is done already.
    watcher = rows[w.id("watcher")]
    assert watcher.done_at is not None and watcher.email_due_at is not None
    # The project row turns in-app back on and e-mail off.
    author = rows[w.id("author")]
    assert author.done_at is None and author.email_due_at is None
    # Both off: no row.
    assert w.id("assignee") not in rows


async def test_service_accounts_get_rows_but_never_mail(db_session, w):
    db_session.add(Watcher(issue_id=w.issue.id, user_id=w.id("agent")))
    await db_session.flush()

    await _comment(db_session, w, mentioned=("agent",))

    [row] = [r for r in await _rows(db_session, w) if r.user_id == w.id("agent")]
    assert (row.kind, row.email_due_at) == ("mention", None)


@pytest.mark.parametrize(
    ("setting", "gets_status_change", "gets_mention"),
    [(None, True, True), ("all", True, True), ("important", False, True), ("none", False, False)],
)
async def test_agent_activity_filters_what_an_agent_does(db_session, w, setting, gets_status_change, gets_mention):
    if setting is not None:
        w.users["watcher"].preferences = {"notifications": {"agent_activity": setting}}
        w.users["mentioned"].preferences = {"notifications": {"agent_activity": setting}}
        await db_session.flush()

    await _update(db_session, w, ("status_id", "1", "2"), by="agent")
    journal = await _journal(db_session, w, "agent")
    await write_for_event(
        db_session,
        IssueEvent("commented", w.issue, w.users["agent"], journal, mentioned_user_ids=(w.id("mentioned"),)),
    )

    who = _by_name(w, {r.user_id: (r.kind, r.reason) for r in await _rows(db_session, w) if r.kind != "comment"})
    assert ("watcher" in who) is gets_status_change
    assert ("mentioned" in who) is gets_mention


async def test_agent_activity_does_not_filter_people(db_session, w):
    w.users["watcher"].preferences = {"notifications": {"agent_activity": "none"}}
    await db_session.flush()

    await _update(db_session, w, ("status_id", "1", "2"))

    assert w.id("watcher") in await _who(db_session, w)


# ---------------------------------------------------------------------------
# Mail after commit
# ---------------------------------------------------------------------------


async def test_mail_is_handed_over_after_commit_and_names_files_added_later(db_session, w):
    notification_mail_channel = _install_email_channel()
    with patch("specivo.tasks.notifications.send_notification_email.delay") as delay:
        journal = await JournalService().add_comment(db_session, w.issue, w.users["actor"], "NWR with a file")
        await JournalService().record_attachment_added(
            db_session, w.issue, w.users["actor"], 1, "trace.log", journal=journal
        )
        delay.assert_not_called()  # nothing leaves before commit
        await db_session.commit()

    to = {call.args[0]: call.args for call in delay.call_args_list}
    assert set(to) == {w.users[n].email for n in ("author", "assignee", "watcher")}
    assert "trace.log" in to[w.users["watcher"].email][3]
    notification_mail_channel()


def _install_email_channel():
    """Register the e-mail channel for this test (the app registers it at start-up); returns the undo."""
    from specivo.services.channels import registry
    from specivo.services.channels.email_channel import EmailChannel

    had = registry.get_channel("email")
    if had is None:
        registry.register_channel(EmailChannel())

    def undo() -> None:
        if had is None:
            registry._channels.pop("email", None)

    return undo


async def test_a_mail_problem_never_fails_the_commit(db_session, w):
    undo = _install_email_channel()
    try:
        with patch("specivo.tasks.notifications.send_notification_email.delay", side_effect=RuntimeError("broker")):
            await _comment(db_session, w)
            await db_session.commit()
    finally:
        undo()
    assert await _rows(db_session, w)


async def test_queued_mail_is_dropped_on_rollback(db_session, w):
    await _comment(db_session, w)
    assert db_session.info.get(notification_mail._PENDING_KEY)
    await db_session.rollback()

    assert not db_session.info.get(notification_mail._PENDING_KEY)


# ---------------------------------------------------------------------------
# Service paths and cost
# ---------------------------------------------------------------------------


async def test_add_comment_records_mentions_and_notifies(db_session, w):
    journal = await JournalService().add_comment(
        db_session, w.issue, w.users["actor"], "NWR over to @nwr_mentioned and @nwr_outsider"
    )

    recorded = await db_session.execute(select(Mention.user_id).where(Mention.journal_id == journal.id))
    assert set(recorded.scalars()) == w.ids("mentioned", "outsider")
    assert _by_name(w, await _who(db_session, w))["mentioned"] == ("mention", "mentioned")


async def test_a_problem_in_the_rules_does_not_fail_the_change(db_session, w, caplog):
    with patch("specivo.services.notification_writer.resolve_channels", side_effect=KeyError("bad category")):
        journal = await JournalService().add_comment(db_session, w.issue, w.users["actor"], "NWR still saved")

    assert journal.id is not None
    assert await _rows(db_session, w) == []
    assert "Could not write notifications" in caplog.text


async def test_the_number_of_queries_does_not_grow_with_recipients(db_session, w):
    async def count_for_comment() -> int:
        statements: list[str] = []

        def _count(conn, cursor, statement, *args) -> None:
            statements.append(statement)

        journal = await _journal(db_session, w, "actor")
        engine = db_session.bind.sync_engine  # type: ignore[union-attr]
        event.listen(engine, "before_cursor_execute", _count)
        try:
            await write_for_event(db_session, IssueEvent("commented", w.issue, w.users["actor"], journal))
        finally:
            event.remove(engine, "before_cursor_execute", _count)
        return len(statements)

    few = await count_for_comment()
    for n in range(15):
        user = UserFactory.build(login=f"nwr_many_{n}", status="active")
        db_session.add(user)
        await db_session.flush()
        await _member(db_session, w.project, user, w.role)
        db_session.add(Watcher(issue_id=w.issue.id, user_id=user.id))
    await db_session.flush()
    clear_role_cache(db_session)
    many = await count_for_comment()

    assert many == few
    assert await db_session.scalar(select(func.count()).select_from(Notification)) >= 18


# ---------------------------------------------------------------------------
# Description mentions read the full text, not the 500-character journal detail
# ---------------------------------------------------------------------------


async def _edit_description(db: AsyncSession, w: World, before: str, after: str) -> dict[str, tuple[str, str]]:
    """Set *before* quietly, then edit it to *after* through the service; the rows of the edit by name."""
    from specivo.schemas.issue import IssueUpdate
    from specivo.services.issue_service import IssueService

    w.issue.description = before
    await db.commit()
    await db.refresh(w.issue)
    await IssueService().update_with_journal(
        db, w.issue, IssueUpdate(description=after, lock_version=w.issue.lock_version), w.users["actor"]
    )
    return {k: v for k, v in _by_name(w, await _who(db, w)).items() if v[0] == "mention"}


async def test_a_mention_added_after_500_characters_is_notified(db_session, w):
    before = "NWR " + "a" * 696
    assert await _edit_description(db_session, w, before, before + " @nwr_mentioned") == {
        "mentioned": ("mention", "mentioned")
    }


async def test_a_mention_cut_at_500_characters_does_not_name_another_login(db_session, w):
    ali = UserFactory.build(login="nwr_ali", status="active")
    db_session.add(ali)
    await db_session.flush()
    await _member(db_session, w.project, ali, w.role)
    clear_role_cache(db_session)
    w.users["ali"] = ali
    after = "b" * 488 + " @nwr_alice_unknown " + "c" * 200  # the cut at 497 leaves "@nwr_ali"

    assert await _edit_description(db_session, w, "NWR before", after) == {}


async def test_an_edit_near_the_start_does_not_notify_mentions_already_there(db_session, w):
    before = "d" * 489 + " @nwr_reader " + "e" * 200 + " @nwr_mentioned"  # the old cut at 497 splits @nwr_reader
    after = before[30:]  # shifts the old mentions to before the 500-character cut

    assert await _edit_description(db_session, w, before, after) == {}


async def test_mentions_are_capped_per_text(db_session, w):
    from specivo.services.mention_service import MAX_MENTIONS, MentionService

    text = " ".join(f"@nwr_ghost_{n}" for n in range(MAX_MENTIONS + 50)) + " @nwr_mentioned"
    logins = MentionService().parse_mentions(text)
    assert len(logins) == MAX_MENTIONS
    assert logins[0] == "nwr_ghost_0" and "nwr_mentioned" not in logins

    statements: list[str] = []

    def _count(conn, cursor, statement, *args) -> None:
        if "FROM users" in statement:
            statements.append(statement)

    engine = db_session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _count)
    try:
        users = await MentionService().mentioned_users(db_session, text, w.users["actor"])
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert users == []  # the real login came after the cap
    assert len(statements) == 1


async def test_an_event_with_nobody_to_tell_reads_only_the_watchers(db_session, w):
    await db_session.execute(Watcher.__table__.delete().where(Watcher.issue_id == w.issue.id))
    w.issue.assigned_to_id = None
    await db_session.flush()
    journal = await _journal(db_session, w, "actor")
    statements: list[str] = []

    def _count(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    engine = db_session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _count)
    try:
        await write_for_event(db_session, IssueEvent("commented", w.issue, w.users["actor"], journal))
    finally:
        event.remove(engine, "before_cursor_execute", _count)

    assert len(statements) == 1 and "watchers" in statements[0]
