"""Rendering notification rows for a reader: sentences, names, links, excerpts, under current permissions.

Covers:
- an accessible row: title, project, subject and link with the journal anchor,
  excerpt, actors, labels
- a row whose issue the reader lost access to: no subject, link, excerpt,
  actors or changes, the generic title
- private notes: no excerpt and no anchor without ``view_private_notes``,
  shown to the note's author and to readers with the permission
- actors the reader may not list are "Someone", without an id
- grouped rows, replies, agent and automation actors
- changes named as the issue history names them; text fields carry no values
- a page of 50 rows costs the same number of queries as a page of 5
- rendering in Thai works with the same rows
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import deactivate, recipient_locale
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, change_entry, event_entry
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.notification_render import NotificationRenderer, render_notifications
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@dataclass
class World:
    project: Project
    reader: User
    actor: User
    stranger: User
    agent: User
    new: IssueStatus
    started: IssueStatus
    reader_member: Member
    lookups: dict[str, int]
    next_number: int = 1

    async def issue(self, db: AsyncSession, subject: str = "Fix login redirect") -> Issue:
        issue = IssueFactory.build(
            project_id=self.project.id,
            project_key=self.project.key,
            sequence_number=self.next_number,
            author_id=self.actor.id,
            subject=subject,
            **self.lookups,
        )
        self.next_number += 1
        db.add(issue)
        await db.flush()
        return issue


async def _member(db: AsyncSession, project: Project, user: User, role: Role) -> Member:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()
    return member


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    deactivate()
    tracker, priority = TrackerFactory.build(), PriorityFactory.build()
    new = StatusFactory.build(name="NRD New")
    started = StatusFactory.build(name="NRD In Progress")
    project = ProjectFactory.build(key="NRD", identifier="nrd", name="Render Desk", is_public=False)
    reader = UserFactory.build(login="nrd_reader", display_name="Rin Reader")
    actor = UserFactory.build(login="nrd_actor", display_name="Maya Chen")
    stranger = UserFactory.build(login="nrd_stranger", display_name="Hidden Person")
    agent = ServiceAccountFactory.build(login="nrd_agent", display_name="Release bot")
    db_session.add_all([tracker, priority, new, started, project, reader, actor, stranger, agent])
    await db_session.flush()
    # The reader lists only members of projects they can see, so the stranger stays hidden.
    role = Role(
        name="nrd-reader",
        permissions=["view_issues"],
        builtin=0,
        issues_visibility="default",
        users_visibility="members_of_visible_projects",
    )
    db_session.add(role)
    await db_session.flush()
    reader_member = await _member(db_session, project, reader, role)
    for user in (actor, agent):
        await _member(db_session, project, user, role)
    await db_session.commit()
    clear_role_cache(db_session)
    lookups = {"tracker_id": tracker.id, "status_id": new.id, "priority_id": priority.id}
    yield World(project, reader, actor, stranger, agent, new, started, reader_member, lookups)
    clear_role_cache(db_session)
    deactivate()


async def _journal(db: AsyncSession, issue: Issue, user: User, notes: str | None, *, private: bool = False) -> Journal:
    count = len((await db.execute(select(Journal.id).where(Journal.issue_id == issue.id))).all())
    journal = Journal(
        issue_id=issue.id,
        project_id=issue.project_id,
        user_id=user.id,
        notes=notes,
        is_private=private,
        sequence=count + 1,
    )
    db.add(journal)
    await db.flush()
    return journal


async def _row(db: AsyncSession, world: World, issue: Issue, **fields) -> Notification:
    fields.setdefault("user_id", world.reader.id)
    fields.setdefault("actor_id", world.actor.id)
    row = NotificationFactory.build(project_id=issue.project_id, issue_id=issue.id, **fields)
    db.add(row)
    await db.flush()
    return row


async def _render(db: AsyncSession, reader: User, *rows: Notification):
    clear_role_cache(db)
    return await render_notifications(db, reader, list(rows))


# ---------------------------------------------------------------------------
# Accessible rows
# ---------------------------------------------------------------------------


async def test_a_comment_renders_with_subject_link_excerpt_and_actor(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    journal = await _journal(db_session, issue, world.actor, "The redirect loops when\n\nthe session cookie is missing")
    row = await _row(db_session, world, issue, kind="comment", reason="watching", journal_id=journal.id)

    [view] = await _render(db_session, world.reader, row)
    assert view.accessible
    assert view.title == "Maya Chen commented"
    assert view.kind_label == "Comment" and view.reason_label == "You are watching"
    assert view.project is not None and (view.project.key, view.project.name) == ("NRD", "Render Desk")
    assert view.subject is not None
    assert (view.subject.ref, view.subject.title) == (issue.display_key, "Fix login redirect")
    assert view.subject.url == f"/issue/{issue.display_key}/#journal-{journal.id}"
    assert view.excerpt == "The redirect loops when the session cookie is missing"
    assert [(a.id, a.name, a.is_agent) for a in view.actors] == [(world.actor.id, "Maya Chen", False)]
    assert view.actor_count == 1 and view.actor_id == world.actor.id


async def test_the_excerpt_is_the_first_200_characters_of_the_raw_notes(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    notes = "**Bold** " + "x" * 400
    journal = await _journal(db_session, issue, world.actor, notes)
    row = await _row(db_session, world, issue, kind="mention", reason="mentioned", journal_id=journal.id)

    [view] = await _render(db_session, world.reader, row)
    assert view.excerpt is not None
    assert view.excerpt.startswith("**Bold** xxx")  # plain text, never rendered Markdown
    assert view.excerpt.endswith("…") and len(view.excerpt) == 201
    assert view.title == "Maya Chen mentioned you"


async def test_grouped_rows_count_events_and_name_their_actors(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    row = await _row(
        db_session,
        world,
        issue,
        kind="comment",
        event_count=3,
        data={"events": [], "actor_ids": [world.agent.id, world.actor.id]},
        actor_id=world.agent.id,
    )
    [view] = await _render(db_session, world.reader, row)
    assert view.title == "3 comments by Release bot and Maya Chen"
    assert [(a.name, a.is_agent, a.agent_label) for a in view.actors] == [
        ("Release bot", True, "AI agent"),
        ("Maya Chen", False, None),
    ]
    assert view.actor_count == 2


async def test_a_reply_and_an_automation_actor(db_session: AsyncSession, world: World) -> None:
    git = (await db_session.execute(select(User).where(User.login == "$git"))).scalar_one()
    # Repository automation is a member of the projects it works in, so the reader may list it.
    role = (await db_session.execute(select(Role).where(Role.name == "nrd-reader"))).scalar_one()
    await _member(db_session, world.project, git, role)
    issue = await world.issue(db_session)
    reply = await _row(db_session, world, issue, kind="comment", reason="reply")
    by_git = await _row(db_session, world, issue, kind="issue_change", actor_id=git.id)

    views = await _render(db_session, world.reader, reply, by_git)
    assert views[0].title == "Maya Chen replied to your comment"
    automation = views[1].actors[0]
    assert automation.is_agent and automation.agent_label == "Automation"
    assert views[1].title == f"{git.display_name} updated the issue"


async def test_an_actor_the_reader_may_not_list_is_someone(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    alone = await _row(db_session, world, issue, kind="assignment", reason="assigned", actor_id=world.stranger.id)
    grouped = await _row(
        db_session,
        world,
        issue,
        kind="comment",
        event_count=2,
        data={"events": [], "actor_ids": [world.stranger.id, world.actor.id]},
    )

    first, second = await _render(db_session, world.reader, alone, grouped)
    assert first.title == "Someone assigned this to you"
    assert [(a.id, a.name) for a in first.actors] == [(None, "Someone")]
    assert first.actor_id is None
    assert second.title == "2 comments by Maya Chen and 1 other"
    assert "Hidden Person" not in repr(first) + repr(second)


async def test_changes_are_named_like_the_history_and_text_fields_carry_no_values(
    db_session: AsyncSession, world: World
) -> None:
    issue = await world.issue(db_session)
    at = utcnow()
    changes = [
        change_entry("status_id", world.new.id, world.started.id),
        change_entry("subject", "Old subject", "New subject"),
        change_entry("assigned_to_id", None, world.stranger.id),
        change_entry("due_date", None, "2026-12-24"),
    ]
    row = await _row(
        db_session,
        world,
        issue,
        kind="status_change",
        data={
            "events": [event_entry(journal_id=None, actor_id=world.actor.id, at=at, changes=changes)],
            "actor_ids": [world.actor.id],
        },
    )

    [view] = await _render(db_session, world.reader, row)
    assert view.title == "Maya Chen changed the status to NRD In Progress"
    by_field = {c.field: c for c in view.changes}
    assert (by_field["status_id"].label, by_field["status_id"].old, by_field["status_id"].new) == (
        "Status",
        "NRD New",
        "NRD In Progress",
    )
    assert (by_field["subject"].label, by_field["subject"].old, by_field["subject"].new) == ("Subject", None, None)
    assert by_field["assigned_to_id"].new is None  # a person the reader may not list is not named
    assert by_field["due_date"].new == "2026-12-24"
    assert "Old subject" not in str(row.data) and "New subject" not in str(row.data)


async def test_a_grouped_row_shows_the_first_old_and_the_last_new_value(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    at = utcnow()
    third = StatusFactory.build(name="NRD Done")
    db_session.add(third)
    await db_session.flush()
    events = [
        event_entry(
            journal_id=None,
            actor_id=world.actor.id,
            at=at - timedelta(minutes=1),
            changes=[change_entry("status_id", world.new.id, world.started.id)],
        ),
        event_entry(
            journal_id=None,
            actor_id=world.actor.id,
            at=at,
            changes=[change_entry("status_id", world.started.id, third.id)],
        ),
    ]
    row = await _row(
        db_session,
        world,
        issue,
        kind="status_change",
        event_count=2,
        data={"events": events, "actor_ids": [world.actor.id]},
    )
    [view] = await _render(db_session, world.reader, row)
    assert [(c.old, c.new) for c in view.changes] == [("NRD New", "NRD Done")]
    assert view.title == "2 status changes by Maya Chen"


# ---------------------------------------------------------------------------
# Lost access, private notes
# ---------------------------------------------------------------------------


async def test_a_row_for_an_issue_the_reader_can_no_longer_see_reveals_nothing(
    db_session: AsyncSession, world: World
) -> None:
    issue = await world.issue(db_session, subject="Secret launch plan")
    journal = await _journal(db_session, issue, world.actor, "Confidential details")
    changes = [change_entry("status_id", world.new.id, world.started.id)]
    row = await _row(
        db_session,
        world,
        issue,
        kind="comment",
        journal_id=journal.id,
        data={
            "events": [event_entry(journal_id=journal.id, actor_id=world.actor.id, at=utcnow(), changes=changes)],
            "actor_ids": [world.actor.id],
        },
    )
    [before] = await _render(db_session, world.reader, row)
    assert before.accessible

    await db_session.execute(delete(MemberRole).where(MemberRole.member_id == world.reader_member.id))
    await db_session.execute(delete(Member).where(Member.id == world.reader_member.id))
    await db_session.flush()

    [view] = await _render(db_session, world.reader, row)
    assert not view.accessible
    assert view.title == "An item you can no longer access"
    assert view.project is None and view.subject is None and view.url is None
    assert view.excerpt is None and view.actors == [] and view.changes == [] and view.actor_count == 0
    text = repr(view)
    for secret in ("Secret launch plan", "Confidential", "Maya Chen", issue.display_key, "Render Desk"):
        assert secret not in text


async def test_a_private_note_is_excerpted_only_for_readers_of_private_notes_and_its_author(
    db_session: AsyncSession, world: World
) -> None:
    issue = await world.issue(db_session)
    note = await _journal(db_session, issue, world.actor, "Only for the team leads", private=True)
    for_reader = await _row(db_session, world, issue, kind="comment", journal_id=note.id)
    for_author = await _row(db_session, world, issue, kind="mention", user_id=world.actor.id, journal_id=note.id)

    [view] = await _render(db_session, world.reader, for_reader)
    assert view.accessible and view.excerpt is None
    assert view.subject is not None and "#journal-" not in view.subject.url

    [own] = await _render(db_session, world.actor, for_author)
    assert own.excerpt == "Only for the team leads"

    leads = Role(
        name="nrd-leads", permissions=["view_issues", "view_private_notes"], builtin=0, issues_visibility="default"
    )
    db_session.add(leads)
    await db_session.flush()
    db_session.add(MemberRole(member_id=world.reader_member.id, role_id=leads.id))
    await db_session.flush()
    [allowed] = await _render(db_session, world.reader, for_reader)
    assert allowed.excerpt == "Only for the team leads"
    assert allowed.subject is not None and allowed.subject.url.endswith(f"#journal-{note.id}")


async def test_a_journal_of_another_issue_is_never_used(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    other = await world.issue(db_session)
    journal = await _journal(db_session, other, world.actor, "Belongs elsewhere")
    row = await _row(db_session, world, issue, kind="comment", journal_id=journal.id)
    [view] = await _render(db_session, world.reader, row)
    assert view.excerpt is None


async def test_a_system_row_without_an_issue_renders(db_session: AsyncSession, world: World) -> None:
    row = NotificationFactory.build(user_id=world.reader.id, kind="system", project_id=None, issue_id=None)
    db_session.add(row)
    await db_session.flush()
    [view] = await _render(db_session, world.reader, row)
    assert view.accessible and view.subject is None and view.title == "System notice"


# ---------------------------------------------------------------------------
# Batch cost, locale
# ---------------------------------------------------------------------------


async def _page(db: AsyncSession, world: World, size: int) -> list[Notification]:
    rows: list[Notification] = []
    now = utcnow()
    for n in range(size):
        issue = await world.issue(db)
        journal = await _journal(db, issue, world.actor, f"Comment {n}", private=n % 3 == 0)
        changes = [
            change_entry("status_id", world.new.id, world.started.id),
            change_entry("assigned_to_id", None, world.actor.id),
        ]
        rows.append(
            await _row(
                db,
                world,
                issue,
                kind=["comment", "status_change", "mention"][n % 3],
                journal_id=journal.id,
                actor_id=[world.actor.id, world.agent.id, world.stranger.id][n % 3],
                data={
                    "events": [event_entry(journal_id=journal.id, actor_id=world.actor.id, at=now, changes=changes)],
                    "actor_ids": [world.actor.id, world.agent.id, world.stranger.id],
                },
            )
        )
    return rows


async def test_rendering_50_rows_costs_the_same_queries_as_5(db_session: AsyncSession, world: World) -> None:
    few = await _page(db_session, world, 5)
    many = await _page(db_session, world, 50)

    async def count(rows: list[Notification]) -> int:
        statements: list[str] = []

        def _count(conn, cursor, statement, *args) -> None:
            statements.append(statement)

        clear_role_cache(db_session)
        engine = db_session.bind.sync_engine  # type: ignore[union-attr]
        event.listen(engine, "before_cursor_execute", _count)
        try:
            views = await NotificationRenderer().render(db_session, world.reader, rows)
        finally:
            event.remove(engine, "before_cursor_execute", _count)
        assert len(views) == len(rows) and all(v.accessible for v in views)
        return len(statements)

    assert await count(many) == await count(few)


async def test_the_same_rows_render_in_thai(db_session: AsyncSession, world: World) -> None:
    rows = await _page(db_session, world, 3)
    with recipient_locale("th"):
        views = await render_notifications(db_session, world.reader, rows)
    assert all(v.title for v in views)
    assert all(v.kind_label for v in views)


async def _write_row(
    db: AsyncSession, world: World, issue: Issue, *, kind: str, actor_id: int, journal_id: int | None = None
) -> int:
    """Write one event for the reader through the notification writer's upsert; returns the row id."""
    from specivo.services.notification_writer import RowSpec, upsert_rows

    [row] = await upsert_rows(
        db,
        [
            RowSpec(
                user_id=world.reader.id,
                kind=kind,
                reason="watching",
                project_id=world.project.id,
                issue_id=issue.id,
                journal_id=journal_id,
                actor_id=actor_id,
                at=utcnow(),
            )
        ],
    )
    return row.id


async def test_events_merged_by_the_writer_name_the_latest_actor_first(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    first = await _journal(db_session, issue, world.actor, "First comment")
    second = await _journal(db_session, issue, world.agent, "Second comment")

    async def write(actor: User, journal: Journal) -> int:
        return await _write_row(db_session, world, issue, kind="comment", actor_id=actor.id, journal_id=journal.id)

    row_id = await write(world.actor, first)
    assert await write(world.agent, second) == row_id
    row = (await db_session.execute(select(Notification).where(Notification.id == row_id))).scalar_one()
    await db_session.refresh(row)
    assert row.event_count == 2
    assert [e["journal_id"] for e in row.data["events"]] == [first.id, second.id]
    assert row.data["actor_ids"] == [world.agent.id, world.actor.id]

    [view] = await _render(db_session, world.reader, row)
    assert view.title == "2 comments by Release bot and Maya Chen"
    assert view.excerpt == "Second comment"


async def test_the_writer_keeps_the_caps(db_session: AsyncSession, world: World) -> None:
    issue = await world.issue(db_session)
    people = [UserFactory.build(login=f"nrd_many_{n}") for n in range(7)]
    db_session.add_all(people)
    await db_session.flush()
    row_id = 0
    for n in range(12):
        row_id = await _write_row(db_session, world, issue, kind="status_change", actor_id=people[n % 7].id)
    row = (await db_session.execute(select(Notification).where(Notification.id == row_id))).scalar_one()
    await db_session.refresh(row)
    assert row.event_count == 12
    assert len(row.data["events"]) == 10
    assert [e["actor_id"] for e in row.data["events"]] == [people[n % 7].id for n in range(2, 12)]
    assert row.data["actor_ids"] == [people[n].id for n in (4, 3, 2, 1, 0)]
