"""Notification state: listing by cursor, counts, read, unread, done, undone, bulk and retention.

Covers:
- cursor paging never skips or repeats a row when rows are inserted between pages
- the state, kind, project and issue filters
- unread counts in total and per kind
- read, done (implies read), undone, unread, and the merge when a row becomes
  unread next to another unread row of its group
- bulk changes by ids and by filter, ``mark_read_for_issue``
- another user's rows and rows outside an API key's project limit are untouched
- every change queues ``notification.changed`` on the user's topic
- retention deletes read or done rows past the period and unread rows past twice it
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.notification import Notification
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.notification_store import NotificationFilter, NotificationStore, purge_old_notifications
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

store = NotificationStore()


@dataclass
class World:
    reader: User
    other: User
    actor: User
    alpha: Project
    beta: Project
    issues: list[Issue]
    beta_issue: Issue


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    reader = UserFactory.build(login="nst_reader")
    other = UserFactory.build(login="nst_other")
    actor = UserFactory.build(login="nst_actor")
    alpha = ProjectFactory.build(key="NSTA", identifier="nsta")
    beta = ProjectFactory.build(key="NSTB", identifier="nstb")
    db_session.add_all([tracker, status, priority, reader, other, actor, alpha, beta])
    await db_session.flush()

    def issue(project: Project, n: int) -> Issue:
        return IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=actor.id,
        )

    issues = [issue(alpha, n) for n in range(1, 6)]
    beta_issue = issue(beta, 1)
    db_session.add_all([*issues, beta_issue])
    await db_session.commit()
    return World(reader, other, actor, alpha, beta, issues, beta_issue)


async def _row(db: AsyncSession, world: World, *, issue: Issue | None = None, **fields) -> Notification:
    issue = issue or world.issues[0]
    fields.setdefault("user_id", world.reader.id)
    fields.setdefault("actor_id", world.actor.id)
    fields.setdefault("project_id", issue.project_id)
    row = NotificationFactory.build(issue_id=issue.id, **fields)
    db.add(row)
    await db.flush()
    return row


async def _ids(db: AsyncSession, user: User) -> set[int]:
    return set((await db.execute(select(Notification.id).where(Notification.user_id == user.id))).scalars())


# ---------------------------------------------------------------------------
# Listing and cursor paging
# ---------------------------------------------------------------------------


async def test_list_is_newest_first_and_pages_by_cursor(db_session: AsyncSession, world: World) -> None:
    now = utcnow()
    rows = [
        await _row(db_session, world, issue=world.issues[i % 5], kind=k, last_event_at=now - timedelta(minutes=i))
        for i, k in enumerate(["comment", "status_change", "issue_change", "mention", "assignment", "status_change"])
    ]
    first = await store.list_page(db_session, world.reader.id, limit=4)
    assert [r.id for r in first.items] == [r.id for r in rows[:4]]
    assert first.next_cursor is not None
    second = await store.list_page(db_session, world.reader.id, cursor=first.next_cursor, limit=4)
    assert [r.id for r in second.items] == [r.id for r in rows[4:]]
    assert second.next_cursor is None


async def test_rows_inserted_between_pages_are_never_skipped_or_repeated(
    db_session: AsyncSession, world: World
) -> None:
    now = utcnow()
    # Equal timestamps on purpose: the id breaks the tie.
    original = [
        await _row(
            db_session, world, issue=world.issues[i % 5], kind=["comment", "issue_change"][i // 5], last_event_at=now
        )
        for i in range(10)
    ]
    seen: list[int] = []
    page = await store.list_page(db_session, world.reader.id, limit=3)
    seen += [r.id for r in page.items]
    inserted = [
        await _row(db_session, world, issue=world.issues[i], kind="mention", last_event_at=now + timedelta(seconds=1))
        for i in range(3)
    ]
    while page.next_cursor:
        page = await store.list_page(db_session, world.reader.id, cursor=page.next_cursor, limit=3)
        seen += [r.id for r in page.items]
        if len(inserted) < 5:
            inserted.append(
                await _row(db_session, world, issue=world.issues[len(inserted)], kind="assignment", last_event_at=now)
            )
    assert len(seen) == len(set(seen))
    assert set(seen) == {r.id for r in original}


async def test_filters_by_state_kind_project_and_issue(db_session: AsyncSession, world: World) -> None:
    now = utcnow()
    unread = await _row(db_session, world, kind="comment")
    read = await _row(db_session, world, issue=world.issues[1], kind="mention", read_at=now)
    done = await _row(db_session, world, issue=world.issues[2], kind="comment", read_at=now, done_at=now)
    beta = await _row(db_session, world, issue=world.beta_issue, kind="status_change")

    async def ids(**kw) -> set[int]:
        return {r.id for r in (await store.list_page(db_session, world.reader.id, NotificationFilter(**kw))).items}

    assert await ids() == {unread.id, read.id, beta.id}
    assert await ids(state="unread") == {unread.id, beta.id}
    assert await ids(state="done") == {done.id}
    assert await ids(state="all") == {unread.id, read.id, done.id, beta.id}
    assert await ids(state="all", kinds=("comment",)) == {unread.id, done.id}
    assert await ids(state="all", project_ids=(world.beta.id,)) == {beta.id}
    assert await ids(state="all", project_ids=()) == set()
    assert await ids(state="all", issue_id=world.issues[1].id) == {read.id}


async def test_limit_is_bounded(db_session: AsyncSession, world: World) -> None:
    with pytest.raises(ValidationError):
        await store.list_page(db_session, world.reader.id, limit=0)
    with pytest.raises(ValidationError):
        await store.list_page(db_session, world.reader.id, limit=101)


async def test_counts_are_unread_only_in_total_and_per_kind(db_session: AsyncSession, world: World) -> None:
    now = utcnow()
    await _row(db_session, world, kind="comment")
    await _row(db_session, world, issue=world.issues[1], kind="comment")
    await _row(db_session, world, kind="mention")
    await _row(db_session, world, issue=world.issues[2], kind="comment", read_at=now)
    await _row(db_session, world, issue=world.issues[3], kind="comment", read_at=now, done_at=now)
    await _row(db_session, world, user_id=world.other.id, kind="comment")

    counts = await store.counts(db_session, world.reader.id)
    assert counts.total == 3
    assert counts.by_kind["comment"] == 2 and counts.by_kind["mention"] == 1
    assert counts.by_kind["assignment"] == 0
    assert await store.unread_count(db_session, world.reader.id) == 3


async def test_only_one_unread_row_per_group(db_session: AsyncSession, world: World) -> None:
    await _row(db_session, world, kind="comment")
    savepoint = await db_session.begin_nested()
    db_session.add(
        NotificationFactory.build(
            user_id=world.reader.id, project_id=world.alpha.id, issue_id=world.issues[0].id, kind="comment"
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await savepoint.rollback()
    # Read rows of the same group are fine
    await _row(db_session, world, kind="comment", read_at=utcnow())


# ---------------------------------------------------------------------------
# State changes
# ---------------------------------------------------------------------------


async def test_read_done_and_undone(db_session: AsyncSession, world: World, realtime_recorder) -> None:
    row = await _row(db_session, world, kind="comment")

    assert await store.mark_read(db_session, world.reader.id, [row.id]) == 1
    await db_session.refresh(row)
    assert row.read_at is not None and row.done_at is None
    assert await store.mark_read(db_session, world.reader.id, [row.id]) == 0  # already read

    other = await _row(db_session, world, issue=world.issues[1], kind="comment")
    assert await store.mark_done(db_session, world.reader.id, [other.id]) == 1
    await db_session.refresh(other)
    assert other.done_at is not None and other.read_at is not None  # done implies read

    assert await store.mark_undone(db_session, world.reader.id, [other.id]) == {other.id: other.id}
    await db_session.refresh(other)
    assert other.done_at is None and other.read_at is not None  # back in the inbox, read

    await db_session.commit()
    events = realtime_recorder.flush()
    assert {e.topics for e in events} == {(f"user:{world.reader.id}",)}
    assert [e.payload for e in events] == [
        {"reason": "read", "notification_id": row.id},
        {"reason": "done", "notification_id": other.id},
        {"reason": "updated", "notification_id": other.id},
    ]


async def test_mark_unread_merges_into_the_unread_row_of_its_group(db_session: AsyncSession, world: World) -> None:
    now = utcnow()
    older = await _row(
        db_session,
        world,
        kind="comment",
        read_at=now,
        last_event_at=now - timedelta(hours=2),
        event_count=2,
        data={
            "events": [{"journal_id": 1, "actor_id": world.actor.id, "at": (now - timedelta(hours=2)).isoformat()}],
            "actor_ids": [world.actor.id],
        },
    )
    newer = await _row(
        db_session,
        world,
        kind="comment",
        actor_id=world.other.id,
        last_event_at=now,
        event_count=3,
        data={
            "events": [{"journal_id": 2, "actor_id": world.other.id, "at": now.isoformat()}],
            "actor_ids": [world.other.id],
        },
    )

    mapping = await store.mark_unread(db_session, world.reader.id, [older.id])
    assert mapping == {older.id: newer.id}
    rows = list(
        (await db_session.execute(select(Notification).where(Notification.user_id == world.reader.id))).scalars()
    )
    assert [r.id for r in rows] == [newer.id]
    merged = rows[0]
    assert merged.event_count == 5
    assert merged.read_at is None and merged.done_at is None
    assert [e["journal_id"] for e in merged.data["events"]] == [1, 2]
    assert merged.data["actor_ids"] == [world.other.id, world.actor.id]


async def test_mark_unread_without_another_unread_row_just_clears_read(db_session: AsyncSession, world: World) -> None:
    row = await _row(db_session, world, kind="mention", read_at=utcnow())
    assert await store.mark_unread(db_session, world.reader.id, [row.id]) == {row.id: row.id}
    await db_session.refresh(row)
    assert row.read_at is None


async def test_two_read_rows_of_one_group_marked_unread_become_one(db_session: AsyncSession, world: World) -> None:
    now = utcnow()
    a = await _row(db_session, world, kind="comment", read_at=now, last_event_at=now - timedelta(minutes=5))
    b = await _row(db_session, world, kind="comment", read_at=now, last_event_at=now)
    mapping = await store.mark_unread(db_session, world.reader.id, [a.id, b.id])
    assert mapping == {a.id: b.id, b.id: b.id}
    assert await _ids(db_session, world.reader) == {b.id}
    assert await store.unread_count(db_session, world.reader.id) == 1


async def test_undone_of_a_row_marked_unread_after_done_merges_too(db_session: AsyncSession, world: World) -> None:
    now = utcnow()
    stale = await _row(db_session, world, kind="comment", done_at=now, last_event_at=now - timedelta(hours=1))
    fresh = await _row(db_session, world, kind="comment", last_event_at=now)
    assert stale.read_at is None  # done without read_at: only an import or an old row looks like this
    mapping = await store.mark_undone(db_session, world.reader.id, [stale.id])
    assert mapping == {stale.id: fresh.id}
    assert await _ids(db_session, world.reader) == {fresh.id}


async def test_another_users_rows_are_never_changed(db_session: AsyncSession, world: World) -> None:
    theirs = await _row(db_session, world, user_id=world.other.id, kind="comment")
    assert await store.mark_read(db_session, world.reader.id, [theirs.id]) == 0
    assert await store.mark_done(db_session, world.reader.id, [theirs.id]) == 0
    assert await store.mark_unread(db_session, world.reader.id, [theirs.id]) == {}
    assert await store.get(db_session, world.reader.id, theirs.id) is None
    await db_session.refresh(theirs)
    assert theirs.read_at is None and theirs.done_at is None


async def test_bulk_by_filter_and_by_ids(db_session: AsyncSession, world: World, realtime_recorder) -> None:
    a = await _row(db_session, world, kind="comment")
    b = await _row(db_session, world, issue=world.issues[1], kind="mention")
    c = await _row(db_session, world, issue=world.beta_issue, kind="comment")

    assert await store.apply(db_session, world.reader.id, "read", filters=NotificationFilter(state="unread")) == 3
    assert await store.unread_count(db_session, world.reader.id) == 0
    assert await store.apply(db_session, world.reader.id, "unread", ids=[a.id, b.id]) == 2
    assert (
        await store.apply(
            db_session, world.reader.id, "done", filters=NotificationFilter(state="all", kinds=("comment",))
        )
        == 2
    )
    assert await store.apply(db_session, world.reader.id, "undone", ids=[a.id, b.id, c.id]) == 2
    await db_session.commit()
    events = realtime_recorder.flush()
    assert [e.payload["reason"] for e in events] == ["bulk", "bulk", "bulk", "bulk"]
    assert all("notification_id" not in e.payload for e in events)


async def test_bulk_needs_exactly_one_target_and_a_known_action(db_session: AsyncSession, world: World) -> None:
    with pytest.raises(ValidationError):
        await store.apply(db_session, world.reader.id, "read")
    with pytest.raises(ValidationError):
        await store.apply(db_session, world.reader.id, "read", ids=[1], filters=NotificationFilter())
    with pytest.raises(ValidationError):
        await store.apply(db_session, world.reader.id, "archive", ids=[1])


async def test_mark_read_for_issue_reads_only_that_issue(db_session: AsyncSession, world: World) -> None:
    first = await _row(db_session, world, kind="comment")
    second = await _row(db_session, world, kind="status_change")
    elsewhere = await _row(db_session, world, issue=world.issues[1], kind="comment")
    theirs = await _row(db_session, world, user_id=world.other.id, kind="comment")

    assert await store.mark_read_for_issue(db_session, world.reader.id, world.issues[0].id) == 2
    for row in (first, second, elsewhere, theirs):
        await db_session.refresh(row)
    assert first.read_at and second.read_at
    assert elsewhere.read_at is None and theirs.read_at is None


async def test_nothing_changed_publishes_nothing(db_session: AsyncSession, world: World, realtime_recorder) -> None:
    assert await store.mark_read(db_session, world.reader.id, [999999]) == 0
    await db_session.commit()
    assert realtime_recorder.flush() == []


# ---------------------------------------------------------------------------
# API key project limit
# ---------------------------------------------------------------------------


async def test_a_project_limited_key_reads_and_changes_only_its_projects(
    db_session: AsyncSession, world: World
) -> None:
    alpha = await _row(db_session, world, kind="comment")
    beta = await _row(db_session, world, issue=world.beta_issue, kind="comment")
    system = NotificationFactory.build(user_id=world.reader.id, kind="system", project_id=None, issue_id=None)
    db_session.add(system)
    await db_session.flush()

    with bound_scope(ProjectScope(frozenset({world.alpha.id}))):
        listed = await store.list_page(db_session, world.reader.id, NotificationFilter(state="all"))
        assert [r.id for r in listed.items] == [alpha.id]
        assert await store.unread_count(db_session, world.reader.id) == 1
        assert (await store.counts(db_session, world.reader.id)).total == 1
        assert await store.get(db_session, world.reader.id, beta.id) is None
        assert await store.mark_read(db_session, world.reader.id, [alpha.id, beta.id, system.id]) == 1
        assert await store.apply(db_session, world.reader.id, "done", filters=NotificationFilter(state="all")) == 1

    for row in (beta, system):
        await db_session.refresh(row)
        assert row.read_at is None and row.done_at is None
    assert await store.unread_count(db_session, world.reader.id) == 2


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


async def test_retention_deletes_old_read_or_done_rows_and_unread_rows_past_twice_the_period(
    db_session: AsyncSession, world: World
) -> None:
    now = utcnow()
    days = 90

    def ago(d: int):
        return now - timedelta(days=d)

    keep = [
        await _row(db_session, world, kind="comment", read_at=now, last_event_at=ago(days - 1)),
        await _row(db_session, world, issue=world.issues[1], kind="comment", last_event_at=ago(days + 1)),
        await _row(db_session, world, issue=world.issues[2], kind="comment", last_event_at=ago(2 * days - 1)),
    ]
    gone = [
        await _row(db_session, world, issue=world.issues[3], kind="comment", read_at=now, last_event_at=ago(days + 1)),
        await _row(
            db_session,
            world,
            issue=world.issues[4],
            kind="comment",
            read_at=now,
            done_at=now,
            last_event_at=ago(days + 5),
        ),
        await _row(db_session, world, issue=world.issues[3], kind="mention", last_event_at=ago(2 * days + 1)),
    ]
    await db_session.commit()

    assert await purge_old_notifications(db_session, days, batch_size=2) == len(gone)
    assert await _ids(db_session, world.reader) == {r.id for r in keep}
    assert await purge_old_notifications(db_session, days) == 0


async def test_retention_zero_keeps_everything(db_session: AsyncSession, world: World) -> None:
    await _row(db_session, world, kind="comment", read_at=utcnow(), last_event_at=utcnow() - timedelta(days=1000))
    assert await purge_old_notifications(db_session, 0) == 0
    total = await db_session.scalar(select(func.count()).select_from(Notification))
    assert total and total >= 1


async def test_deleting_the_issue_removes_its_rows(db_session: AsyncSession, world: World) -> None:
    row = await _row(db_session, world, issue=world.issues[4], kind="comment")
    await db_session.commit()
    await db_session.execute(Issue.__table__.delete().where(Issue.id == world.issues[4].id))
    assert await db_session.scalar(select(func.count()).where(Notification.id == row.id)) == 0


# ---------------------------------------------------------------------------
# Moved issues, group locks, scope of the merge
# ---------------------------------------------------------------------------


async def test_a_row_follows_its_issue_to_another_project(db_session: AsyncSession, world: World) -> None:
    from specivo.services.issue_service import IssueService

    issue = world.issues[4]
    row = await _row(db_session, world, issue=issue, kind="comment")
    world.beta.issue_sequence = 1  # the fixture created NSTB-1 directly
    await db_session.flush()
    await IssueService().move(db_session, issue, world.beta, world.actor)
    await db_session.refresh(row)
    assert row.project_id == world.beta.id

    beta_rows = await store.list_page(db_session, world.reader.id, NotificationFilter(project_ids=(world.beta.id,)))
    assert [r.id for r in beta_rows.items] == [row.id]

    with bound_scope(ProjectScope(frozenset({world.alpha.id}))):
        assert (await store.list_page(db_session, world.reader.id, NotificationFilter(state="all"))).items == []
        assert await store.unread_count(db_session, world.reader.id) == 0
        assert await store.mark_read(db_session, world.reader.id, [row.id]) == 0


async def test_a_stale_project_id_never_reaches_a_key_limited_to_the_old_project(
    db_session: AsyncSession, world: World
) -> None:
    issue = world.issues[3]
    row = await _row(db_session, world, issue=issue, kind="mention")
    # The issue changes project behind the row's back: the row still says alpha.
    await db_session.execute(Issue.__table__.update().where(Issue.id == issue.id).values(project_id=world.beta.id))
    await db_session.refresh(row)
    assert row.project_id == world.alpha.id

    with bound_scope(ProjectScope(frozenset({world.alpha.id}))):
        assert (await store.list_page(db_session, world.reader.id, NotificationFilter(state="all"))).items == []
        assert (await store.counts(db_session, world.reader.id)).total == 0
        assert await store.get(db_session, world.reader.id, row.id) is None
        assert await store.mark_done(db_session, world.reader.id, [row.id]) == 0
        assert await store.apply(db_session, world.reader.id, "read", filters=NotificationFilter(state="all")) == 0
    with bound_scope(ProjectScope(frozenset({world.alpha.id, world.beta.id}))):
        assert await store.unread_count(db_session, world.reader.id) == 1


async def _advisory_locks(db: AsyncSession) -> int:
    sql = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
    return int((await db.execute(text(sql))).scalar_one())


async def test_mark_unread_takes_the_group_lock_before_reading_the_group(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import notification_store

    row = await _row(db_session, world, kind="comment", read_at=utcnow())
    calls: list[tuple[int, list[str]]] = []
    real = notification_store.lock_groups

    async def recording(session, user_id, keys):
        calls.append((user_id, sorted(keys)))
        await real(session, user_id, keys)

    monkeypatch.setattr(notification_store, "lock_groups", recording)
    before = await _advisory_locks(db_session)
    await store.mark_unread(db_session, world.reader.id, [row.id])
    assert calls == [(world.reader.id, [row.group_key])]
    assert await _advisory_locks(db_session) == before + 1  # held until the transaction ends


async def test_writing_an_event_takes_the_same_group_lock(db_session: AsyncSession, world: World) -> None:
    from specivo.services.notification_writer import RowSpec, upsert_rows

    before = await _advisory_locks(db_session)
    await upsert_rows(
        db_session,
        [
            RowSpec(
                user_id=world.reader.id,
                kind="comment",
                reason="watching",
                project_id=world.alpha.id,
                issue_id=world.issues[0].id,
                journal_id=None,
                actor_id=world.actor.id,
                at=utcnow(),
            )
        ],
    )
    assert await _advisory_locks(db_session) == before + 1
    # The same lock key: locking the group again in this transaction adds no new lock.
    from specivo.services.notification_store import lock_groups

    await lock_groups(db_session, world.reader.id, [f"comment:issue:{world.issues[0].id}"])
    assert await _advisory_locks(db_session) == before + 1


async def test_the_merge_never_folds_a_row_outside_the_keys_projects(db_session: AsyncSession, world: World) -> None:
    issue = world.issues[2]
    target = await _row(db_session, world, issue=issue, kind="comment", read_at=utcnow())
    # Inconsistent on purpose: an unread row of the same group recorded under beta.
    outside = await _row(db_session, world, issue=issue, kind="comment", project_id=world.beta.id)

    savepoint = await db_session.begin_nested()
    with bound_scope(ProjectScope(frozenset({world.alpha.id}))), pytest.raises(IntegrityError):
        await store.mark_unread(db_session, world.reader.id, [target.id])
    await savepoint.rollback()
    assert outside.id in await _ids(db_session, world.reader)
