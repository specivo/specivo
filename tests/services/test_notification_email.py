"""Notification e-mail from the rows: the immediate path, the sweeper, coalescing, skip when read, exclusions.

A private project whose members hold ``view_issues`` (visibility ``all``).
One issue written by ``author`` and watched by ``watcher`` and ``thai``
(language ``th``, timezone ``Asia/Bangkok``); ``mentioned`` is a member who
does not watch; ``agent`` is a service account that watches. ``actor``
makes every change.

Mail is captured at ``send_notification_email.delay`` (to, subject, html,
text, headers). Rows due at commit are handed to ``deliver_notification_emails``
(patched); the tests run the delivery on their own session with
``deliver_handed_over`` and the sweeper with ``sweep_mail``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import notification_email
from specivo.services.domain_events import IssueEvent, IssueSnapshot
from specivo.services.journal_service import JournalService
from specivo.services.notification_email import claim_due, deliver_due
from specivo.services.notification_store import NotificationStore
from specivo.services.notification_writer import RowSpec, upsert_rows, write_for_event
from specivo.services.permission_service import clear_role_cache
from specivo.testing.notification_email import deliver_handed_over, sweep_mail, wait_for_hand_offs
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

SEND = "specivo.tasks.notifications.send_notification_email.delay"
HANDOFF = "specivo.tasks.notifications.deliver_notification_emails.delay"
#: Past the default delay of 10 minutes.
LATER = timedelta(minutes=11)
NAMES = ("actor", "author", "watcher", "thai", "mentioned", "agent")


@dataclass
class World:
    project: Project
    issue: Issue
    users: dict[str, User]

    def id(self, name: str) -> int:
        return self.users[name].id

    def email(self, name: str) -> str:
        return self.users[name].email


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="NEM Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="NEM Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="NEM Normal")
    project = ProjectFactory.build(key="NEM", identifier="nem", is_public=False)
    role = Role(
        name="NEM Developer",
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
        extra = {"language": "th", "timezone": "Asia/Bangkok"} if name == "thai" else {"language": "en"}
        users[name] = factory.build(
            login=f"nem_{name}",
            status="active",
            email=f"nem_{name}@example.com",
            display_name=f"Nem {name.title()}",
            **extra,
        )
        db.add(users[name])
    await db.flush()
    for user in users.values():
        member = Member(project_id=project.id, user_id=user.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    issue: Issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        subject="NEM subject",
        author_id=users["author"].id,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
    )
    db.add(issue)
    await db.flush()
    for name in ("watcher", "thai", "agent"):
        db.add(Watcher(issue_id=issue.id, user_id=users[name].id))
    await db.commit()
    clear_role_cache(db)
    return World(project, issue, users)


@contextmanager
def _outbox() -> Iterator[tuple[MagicMock, MagicMock]]:
    """``(send, handoff)``: the captured ``send_notification_email`` and ``deliver_notification_emails`` calls."""
    with patch(SEND) as send, patch(HANDOFF) as handoff:
        try:
            yield send, handoff
        finally:
            wait_for_hand_offs()


def _to(send: MagicMock) -> list[str]:
    return [call.args[0] for call in send.call_args_list]


def _mail_to(send: MagicMock, address: str) -> tuple[str, str, dict[str, str]]:
    """``(subject, text, headers)`` of the one mail sent to *address*."""
    [call] = [c for c in send.call_args_list if c.args[0] == address]
    return call.args[1], call.args[3], call.args[4]


async def _comment(db: AsyncSession, w: World, notes: str, by: str = "actor") -> Journal:
    journal = await JournalService().add_comment(session=db, issue=w.issue, user=w.users[by], notes=notes)
    await db.commit()
    return journal


async def _status_change(db: AsyncSession, w: World) -> None:
    event = IssueEvent(
        "updated", w.issue, w.users["actor"], None, IssueSnapshot.of(w.issue), (("attr", "status_id", "1", "2"),)
    )
    await write_for_event(db, event)
    await db.commit()


async def _row(db: AsyncSession, w: World, name: str, kind: str = "comment") -> Notification:
    [row] = (
        (
            await db.execute(
                select(Notification)
                .where(Notification.user_id == w.id(name), Notification.kind == kind)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return row


# ---------------------------------------------------------------------------
# Immediate path
# ---------------------------------------------------------------------------


async def test_a_mention_is_mailed_right_after_commit(db_session, w):
    with _outbox() as (send, handoff):
        await _comment(db_session, w, "NEM please look @nem_mentioned")
        wait_for_hand_offs()
        [call] = handoff.call_args_list
        mention = await _row(db_session, w, "mentioned", "mention")
        assert call.args[0] == [mention.id]  # only the direct row; the watchers' comments wait
        assert await deliver_handed_over(db_session, handoff) == 1

    subject, text, headers = _mail_to(send, w.email("mentioned"))
    assert _to(send) == [w.email("mentioned")]
    assert subject == f"[{w.issue.display_key}] NEM subject"
    assert headers["X-Specivo-Event"] == "mention"
    assert text.splitlines()[0] == "Nem Actor mentioned you"
    assert "NEM please look @nem_mentioned" in text
    mention = await _row(db_session, w, "mentioned", "mention")
    assert mention.email_due_at is None
    assert mention.emailed_event_count == 1


async def test_a_rolled_back_request_sends_nothing(db_session, w):
    with _outbox() as (send, handoff):
        await JournalService().add_comment(
            session=db_session, issue=w.issue, user=w.users["actor"], notes="NEM @nem_mentioned"
        )
        await db_session.rollback()
        await db_session.commit()
        wait_for_hand_offs()
        handoff.assert_not_called()
        assert await sweep_mail(db_session, later=LATER) == 0
    send.assert_not_called()


async def test_the_immediate_task_and_the_sweeper_mail_a_row_once(db_session, w):
    with _outbox() as (send, handoff):
        await _comment(db_session, w, "NEM @nem_mentioned")
        # The sweeper got there first; the hand-off then finds nothing due.
        assert await sweep_mail(db_session) == 1
        assert await deliver_handed_over(db_session, handoff) == 0
    assert _to(send) == [w.email("mentioned")]


async def test_a_reply_is_mailed_at_once(db_session, w):
    parent = await _comment(db_session, w, "NEM question", by="author")
    with _outbox() as (send, handoff):
        await JournalService().add_comment(
            session=db_session, issue=w.issue, user=w.users["actor"], notes="NEM answer", reply_to_id=parent.id
        )
        await db_session.commit()
        await deliver_handed_over(db_session, handoff)
    assert _to(send) == [w.email("author")]


# ---------------------------------------------------------------------------
# Sweeper: delay, coalescing, skip when read
# ---------------------------------------------------------------------------


async def test_three_comments_in_the_delay_make_one_mail_and_a_later_one_a_second(db_session, w):
    with _outbox() as (send, _handoff):
        for note in ("NEM first", "NEM second", "NEM third"):
            await _comment(db_session, w, note)
        assert await sweep_mail(db_session) == 0  # still inside the delay
        await sweep_mail(db_session, later=LATER)

        _subject, text, headers = _mail_to(send, w.email("watcher"))
        assert headers["X-Specivo-Event"] == "comment"
        assert text.splitlines()[0] == "3 comments by Nem Actor"
        assert text.index("NEM first") < text.index("NEM second") < text.index("NEM third")
        assert text.count("Nem Actor commented (") == 3
        row = await _row(db_session, w, "watcher")
        assert (row.event_count, row.emailed_event_count, row.email_due_at) == (3, 3, None)

        send.reset_mock()
        fourth = await _comment(db_session, w, "NEM fourth")
        await sweep_mail(db_session, later=LATER)

    _subject, text, _headers = _mail_to(send, w.email("watcher"))
    assert text.splitlines()[0] == "Nem Actor commented"
    assert "NEM fourth" in text
    assert "NEM first" not in text and "NEM third" not in text
    assert f"#journal-{fourth.id}" in text


async def test_a_comment_read_in_the_app_before_the_delay_ends_is_not_mailed(db_session, w):
    with _outbox() as (send, _handoff):
        await _comment(db_session, w, "NEM read me")
        row = await _row(db_session, w, "watcher")
        await NotificationStore().mark_read(db_session, w.users["watcher"].id, [row.id])
        await db_session.commit()
        await sweep_mail(db_session, later=LATER)

    assert w.email("watcher") not in _to(send)
    assert w.email("thai") in _to(send)
    row = await _row(db_session, w, "watcher")
    assert row.email_due_at is None
    assert row.emailed_event_count == row.event_count


async def test_a_comment_marked_done_is_not_mailed(db_session, w):
    with _outbox() as (send, _handoff):
        await _comment(db_session, w, "NEM done")
        row = await _row(db_session, w, "watcher")
        await NotificationStore().mark_done(db_session, w.users["watcher"].id, [row.id])
        await db_session.commit()
        await sweep_mail(db_session, later=LATER)
    assert w.email("watcher") not in _to(send)


async def test_a_row_for_email_only_is_mailed_although_it_is_done(db_session, w):
    db_session.add(NotificationPreference(user_id=w.id("watcher"), project_id=None, category="comments", in_app=False))
    await db_session.commit()
    with _outbox() as (send, _handoff):
        await _comment(db_session, w, "NEM mail only")
        row = await _row(db_session, w, "watcher")
        assert row.done_at is not None and row.data["email_only"] is True
        await sweep_mail(db_session, later=LATER)
    assert w.email("watcher") in _to(send)


async def test_status_changes_are_mailed_only_when_switched_on(db_session, w):
    with _outbox() as (send, _handoff):
        await _status_change(db_session, w)
        await sweep_mail(db_session, later=LATER)
        assert send.call_count == 0

        db_session.add(NotificationPreference(user_id=w.id("watcher"), project_id=None, category="changes", email=True))
        await db_session.commit()
        row = await _row(db_session, w, "watcher", "status_change")
        await NotificationStore().mark_read(db_session, w.users["watcher"].id, [row.id])
        await db_session.commit()
        await _status_change(db_session, w)
        await sweep_mail(db_session, later=LATER)

    assert _to(send) == [w.email("watcher")]
    _subject, text, headers = _mail_to(send, w.email("watcher"))
    assert headers["X-Specivo-Event"] == "updated"
    assert text.splitlines()[0] == "Updated by Nem Actor"


async def test_a_second_sweep_sends_nothing(db_session, w):
    with _outbox() as (send, _handoff):
        await _comment(db_session, w, "NEM once")
        first = await sweep_mail(db_session, later=LATER)
        second = await sweep_mail(db_session, later=LATER)
    assert first == 2  # watcher and thai
    assert second == 0
    assert send.call_count == 2


async def test_a_row_already_mailed_is_settled_without_a_mail(db_session, w):
    await _comment(db_session, w, "NEM covered")
    row = await _row(db_session, w, "watcher")
    row.emailed_event_count = row.event_count
    await db_session.commit()
    with _outbox() as (send, _handoff):
        await sweep_mail(db_session, later=LATER)
    assert w.email("watcher") not in _to(send)
    assert (await _row(db_session, w, "watcher")).email_due_at is None


async def test_rows_merged_by_mark_unread_mail_only_what_was_not_mailed(db_session, w):
    store = NotificationStore()
    watcher = w.users["watcher"]
    with _outbox() as (send, _handoff):
        await _comment(db_session, w, "NEM old one")
        await sweep_mail(db_session, later=LATER)  # mailed: emailed_event_count 1
        old = await _row(db_session, w, "watcher")
        await store.mark_read(db_session, watcher.id, [old.id])
        await db_session.commit()
        await _comment(db_session, w, "NEM new one")  # a new unread row of the same group
        await store.mark_unread(db_session, watcher.id, [old.id])  # folds the two rows into one
        await db_session.commit()
        send.reset_mock()
        await sweep_mail(db_session, later=LATER)

    row = await _row(db_session, w, "watcher")
    assert (row.event_count, row.emailed_event_count) == (2, 2)
    _subject, text, _headers = _mail_to(send, w.email("watcher"))
    assert "NEM new one" in text and "NEM old one" not in text


async def test_a_broker_failure_leaves_the_row_due(db_session, w):
    await _comment(db_session, w, "NEM retry")
    with patch(SEND, side_effect=ConnectionError("broker down")):
        result = await deliver_due(db_session, now=utcnow() + LATER)
    assert result.stopped and result.sent == 0
    assert (await _row(db_session, w, "watcher")).email_due_at is not None
    with _outbox() as (send, _handoff):
        assert await sweep_mail(db_session, later=LATER) == 2
    assert sorted(_to(send)) == sorted([w.email("watcher"), w.email("thai")])


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------


async def _due_row(db: AsyncSession, w: World, name: str) -> None:
    """A comment row for *name* due now, written directly (the writer would not mail a service account)."""
    now = utcnow()
    await upsert_rows(
        db,
        [
            RowSpec(
                user_id=w.id(name),
                kind="comment",
                reason="watching",
                project_id=w.project.id,
                issue_id=w.issue.id,
                journal_id=None,
                actor_id=w.id("actor"),
                at=now,
                email_due_at=now,
            )
        ],
    )
    await db.commit()


async def test_service_accounts_are_never_mailed(db_session, w):
    await _due_row(db_session, w, "agent")
    with _outbox() as (send, _handoff):
        assert await sweep_mail(db_session) == 0
    send.assert_not_called()
    assert (await _row(db_session, w, "agent")).email_due_at is None


@pytest.mark.parametrize("change", ["no_address", "locked", "lost_access", "email_off"])
async def test_recipients_who_no_longer_qualify_get_nothing(db_session, w, change):
    await _due_row(db_session, w, "watcher")
    watcher = w.users["watcher"]
    if change == "no_address":
        watcher.email = ""
    elif change == "locked":
        watcher.status = "locked"
    elif change == "lost_access":
        await db_session.execute(delete(Member).where(Member.user_id == watcher.id, Member.project_id == w.project.id))
        clear_role_cache(db_session)
    else:
        db_session.add(NotificationPreference(user_id=watcher.id, project_id=None, category="comments", email=False))
    await db_session.commit()

    with _outbox() as (send, _handoff):
        assert await sweep_mail(db_session) == 0
    send.assert_not_called()
    assert (await _row(db_session, w, "watcher")).email_due_at is None


# ---------------------------------------------------------------------------
# Language and timezone of the recipient
# ---------------------------------------------------------------------------


async def test_each_recipient_reads_the_mail_in_their_language_and_timezone(db_session, w):
    at = datetime(2026, 11, 6, 14, 5, tzinfo=UTC)  # 21:05 in Bangkok
    with _outbox() as (send, _handoff):
        with patch("specivo.services.notification_writer.utcnow", return_value=at):
            await _comment(db_session, w, "NEM in two languages")
        await sweep_mail(db_session, at=at, later=LATER)

    _subject, thai, _headers = _mail_to(send, w.email("thai"))
    _subject, english, _headers = _mail_to(send, w.email("watcher"))
    assert thai.splitlines()[0] == "Nem Actor แสดงความคิดเห็น"
    assert "21:05" in thai and "(Asia/Bangkok)" in thai
    assert english.splitlines()[0] == "Nem Actor commented"
    assert "Nov 6, 2026, 14:05 (UTC)" in english


async def test_a_combined_mail_is_rendered_in_the_recipient_language(db_session, w):
    with _outbox() as (send, _handoff):
        await _comment(db_session, w, "NEM one")
        await _comment(db_session, w, "NEM two")
        await sweep_mail(db_session, later=LATER)
    _subject, thai, _headers = _mail_to(send, w.email("thai"))
    _subject, english, _headers = _mail_to(send, w.email("watcher"))
    assert english.splitlines()[0] == "2 comments by Nem Actor"
    # Each event in the recipient's language (the grouped lead follows once the catalogue has it).
    assert thai.count("Nem Actor แสดงความคิดเห็น") == 2
    assert "Nem Actor commented" not in thai


# ---------------------------------------------------------------------------
# Robustness of the delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["note_made_private", "user_locked"])
async def test_a_later_batch_sees_changes_made_after_an_earlier_one(db_session, w, change):
    journal = await _comment(db_session, w, "NEM secret plan")
    watcher_row, thai_row = await _row(db_session, w, "watcher"), await _row(db_session, w, "thai")
    # Order the two rows: the watcher's batch first, then the Thai reader's.
    watcher_row.email_due_at = utcnow() - timedelta(minutes=2)
    thai_row.email_due_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    thai_id = w.id("thai")

    with _outbox() as (send, _handoff):
        first = await deliver_due(db_session, limit=1)
        assert first.sent == 1 and _to(send) == [w.email("watcher")]
        # Changed behind the session's back, as another request would: the objects loaded above are stale.
        if change == "note_made_private":
            stmt = update(Journal).where(Journal.id == journal.id).values(is_private=True)
        else:
            stmt = update(User).where(User.id == thai_id).values(status="locked")
        await db_session.execute(stmt.execution_options(synchronize_session=False))
        await db_session.commit()
        await deliver_due(db_session, limit=1)

    if change == "note_made_private":
        _subject, text, _headers = _mail_to(send, w.email("thai"))
        assert "NEM secret plan" not in text  # the Thai reader may not read private notes
    else:
        assert w.email("thai") not in _to(send)


async def _due_comment_rows(db: AsyncSession, w: World, count: int, *, due: datetime | None = None) -> list[int]:
    """*count* new issues with a comment each, and a watcher row per issue due at *due* (default now)."""
    now = utcnow()
    specs: list[RowSpec] = []
    for n in range(count):
        issue: Issue = IssueFactory.build(
            project_id=w.project.id,
            project_key=w.project.key,
            subject=f"NEM batch {n}",
            author_id=w.id("author"),
            tracker_id=w.issue.tracker_id,
            status_id=w.issue.status_id,
            priority_id=w.issue.priority_id,
        )
        db.add(issue)
        await db.flush()
        journal = Journal(issue_id=issue.id, project_id=w.project.id, user_id=w.id("actor"), notes="NEM", sequence=1)
        db.add(journal)
        await db.flush()
        specs.append(
            RowSpec(
                user_id=w.id("watcher"),
                kind="comment",
                reason="watching",
                project_id=w.project.id,
                issue_id=issue.id,
                journal_id=journal.id,
                actor_id=w.id("actor"),
                at=now,
                email_due_at=due or now,
            )
        )
    written = await upsert_rows(db, specs)
    await db.commit()
    return [row.id for row in written]


async def test_the_queries_of_a_batch_do_not_grow_with_its_rows(db_session, w):
    async def statements_for(count: int) -> int:
        await _due_comment_rows(db_session, w, count)
        seen: list[str] = []

        def _count(conn, cursor, statement, *args) -> None:
            seen.append(statement)

        engine = db_session.bind.sync_engine  # type: ignore[union-attr]
        event.listen(engine, "before_cursor_execute", _count)
        try:
            claim = await claim_due(db_session, limit=count)
        finally:
            event.remove(engine, "before_cursor_execute", _count)
        await db_session.commit()
        assert len(claim.outgoing) == count
        return len(seen)

    few = await statements_for(5)
    many = await statements_for(20)
    assert many <= few + 2, (few, many)


async def test_one_row_that_cannot_be_built_does_not_block_the_others(db_session, w):
    ids = await _due_comment_rows(db_session, w, 3)
    real = notification_email._assemble

    def assemble(row, *args, **kwargs):
        if row.id == ids[1]:
            raise RuntimeError("bad row")
        return real(row, *args, **kwargs)

    with _outbox() as (send, _handoff), patch.object(notification_email, "_assemble", assemble):
        assert await sweep_mail(db_session) == 2
    due = (await db_session.execute(select(Notification.email_due_at).where(Notification.id.in_(ids)))).scalars()
    assert set(due) == {None}  # the bad row is settled too, so it never blocks a sweep
    assert send.call_count == 2


async def test_a_refused_mail_is_skipped_but_a_broker_failure_puts_the_rest_back(db_session, w):
    ids = await _due_comment_rows(db_session, w, 3)
    with patch(SEND, side_effect=[ValueError("refused"), None, ConnectionError("broker down")]) as send:
        result = await deliver_due(db_session)
    assert (result.selected, result.sent, result.stopped) == (3, 1, True)
    rows = {
        r.id: r
        for r in (
            await db_session.execute(
                select(Notification).where(Notification.id.in_(ids)).execution_options(populate_existing=True)
            )
        ).scalars()
    }
    order = [c.args[2] for c in send.call_args_list]  # the html of each attempt, in row order
    assert len(order) == 3
    # The refused and the queued mail are settled; the one the broker never got is due again.
    assert [rows[i].email_due_at is None for i in ids] == [True, True, False]
    assert [rows[i].emailed_event_count for i in ids] == [1, 1, 0]


async def test_the_sweep_starts_no_batch_past_its_time_budget(db_session, w):
    await _due_comment_rows(db_session, w, 3)
    ticks = iter([0.0, 10.0, 250.0, 500.0])
    with _outbox() as (send, _handoff):
        sent = await notification_email.sweep(db_session, batch_size=1, budget_seconds=240, clock=lambda: next(ticks))
    assert sent == 2  # after the second batch 250 s have passed: no third
    assert send.call_count == 2


async def test_the_immediate_task_mails_rows_the_writer_found_due_whatever_the_clock(db_session, w):
    [row_id] = await _due_comment_rows(db_session, w, 1, due=utcnow() + timedelta(minutes=5))
    with _outbox() as (send, _handoff):
        assert await sweep_mail(db_session) == 0  # not due for the sweeper
        result = await deliver_due(db_session, ids=[row_id])
    assert result.sent == 1
    assert _to(send) == [w.email("watcher")]


async def test_the_hand_off_does_not_block_the_commit(db_session, w):
    release = threading.Event()
    with patch(HANDOFF, side_effect=lambda ids: release.wait(5)) as handoff:
        await JournalService().add_comment(
            session=db_session, issue=w.issue, user=w.users["actor"], notes="NEM @nem_mentioned"
        )
        started = time.monotonic()
        await db_session.commit()
        assert time.monotonic() - started < 1  # the publish waits on its thread, not here
        release.set()
        wait_for_hand_offs()
    assert handoff.call_count == 1
