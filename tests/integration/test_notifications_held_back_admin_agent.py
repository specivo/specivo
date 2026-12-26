"""Notifications follow an administrator agent's effective rights, not its stored flag.

World: a private project ``HBN`` whose ``Reader`` role grants ``view_issues``
with ``issues_visibility = 'default'`` (private issues only to their author
and assignee) and no ``view_private_notes``. In it:

- ``actor``, a member who makes every change;
- ``held``, an administrator service account working for ``dana``, who is not
  an administrator; both are ``Reader`` members, so it sees public issues by
  its own role (and its reads are bound to what ``dana`` sees);
- ``kept``, an administrator service account working for ``boss``, an
  administrator person; no membership;
- ``loner``, an administrator service account working for nobody;
- ``boss`` and ``reader`` (a ``Reader`` member), people.

Everyone but ``actor`` watches every issue. ``held`` gets no row for a hidden
issue or a private note, and its inbox (pages and counts) leaves out rows
written earlier about issues it cannot see. ``kept`` and the people are
notified as before. The admin user page says when an agent is held back.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.notifications import specivo_notifications
from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, group_key
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import acting_principal
from specivo.services.acting_principal import account_holds_admin, admin_account_ids
from specivo.services.api_key_service import ApiKeyService
from specivo.services.domain_events import IssueEvent, IssueSnapshot
from specivo.services.notification_writer import write_for_event
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

WATCHERS = ("held", "kept", "boss", "reader")


@dataclass
class World:
    project: Project
    users: dict[str, User]
    keys: dict[str, str]
    lookups: dict[str, int]

    def id(self, name: str) -> int:
        return self.users[name].id

    def ids(self, *names: str) -> set[int]:
        return {self.users[name].id for name in names}


async def _member(db: AsyncSession, project: Project, user: User, role: Role) -> None:
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="HBN Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="HBN Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="HBN Normal")
    project = ProjectFactory.build(key="HBN", identifier="hbn", is_public=False)
    role = Role(name="HBN Reader", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db.add_all([tracker, priority, project, role])
    await db.flush()

    users: dict[str, User] = {
        "actor": UserFactory.build(login="hbn_actor", status="active"),
        "dana": UserFactory.build(login="hbn_dana", status="active"),
        "boss": AdminUserFactory.build(login="hbn_boss", status="active"),
        "reader": UserFactory.build(login="hbn_reader", status="active"),
    }
    db.add_all(users.values())
    await db.flush()
    for name, person in (("held", "dana"), ("kept", "boss"), ("loner", None)):
        users[name] = ServiceAccountFactory.build(
            login=f"hbn_{name}", status="active", is_admin=True, works_for_id=users[person].id if person else None
        )
        db.add(users[name])
    await db.flush()
    for name in ("actor", "held", "reader", "dana"):
        await _member(db, project, users[name], role)
    keys: dict[str, str] = {}
    for name in ("held", "kept"):
        _key, keys[name] = await ApiKeyService().create_key(db, users[name].id, f"hbn-{name}", check_scope_access=False)
    await db.commit()
    clear_role_cache(db)
    lookups = {"tracker_id": tracker.id, "status_id": status.id, "priority_id": priority.id}
    return World(project, users, keys, lookups)


async def _issue(db: AsyncSession, w: World, *, private: bool, assignee: str | None = None) -> Issue:
    issue: Issue = IssueFactory.build(
        assigned_to_id=w.id(assignee) if assignee else None,
        project_id=w.project.id,
        project_key=w.project.key,
        subject="HBN hidden subject" if private else "HBN public subject",
        is_private=private,
        author_id=w.id("actor"),
        **w.lookups,
    )
    db.add(issue)
    await db.flush()
    db.add_all([Watcher(issue_id=issue.id, user_id=w.id(name)) for name in WATCHERS])
    await db.commit()
    return issue


async def _notified(db: AsyncSession, issue: Issue) -> set[int]:
    rows = await db.execute(select(Notification.user_id).where(Notification.issue_id == issue.id))
    return set(rows.scalars().all())


async def _comment(db: AsyncSession, w: World, issue: Issue, *, private: bool) -> None:
    journal = Journal(
        issue_id=issue.id,
        project_id=w.project.id,
        user_id=w.id("actor"),
        notes="HBN note",
        is_private=private,
        sequence=1,
    )
    db.add(journal)
    await db.flush()
    await write_for_event(db, IssueEvent("commented", issue, w.users["actor"], journal))
    await db.commit()


def _headers(w: World, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {w.keys[who]}"}


def _inbox_row(
    w: World, issue: Issue, *, read_at: datetime | None = None, done_at: datetime | None = None
) -> Notification:
    return NotificationFactory.build(
        user_id=w.id("held"),
        issue_id=issue.id,
        project_id=issue.project_id,
        kind="status_change",
        read_at=read_at,
        done_at=done_at,
    )


# ---------------------------------------------------------------------------
# The rule for stored accounts
# ---------------------------------------------------------------------------


async def test_the_sql_rule_matches_account_holds_admin(db_session: AsyncSession, world: World) -> None:
    names = ("held", "kept", "loner", "boss", "dana", "reader")
    expected = {world.id(n) for n in names if await account_holds_admin(db_session, world.users[n])}
    assert expected == world.ids("kept", "loner", "boss")
    assert await admin_account_ids(db_session, [world.id(n) for n in names]) == expected


async def test_an_inactive_admin_person_holds_back_its_agent(db_session: AsyncSession, world: World) -> None:
    world.users["boss"].status = "locked"
    await db_session.flush()
    assert await admin_account_ids(db_session, world.ids("kept", "boss")) == world.ids("boss")


# ---------------------------------------------------------------------------
# Writing rows
# ---------------------------------------------------------------------------


async def test_a_hidden_issue_notifies_no_held_back_admin_agent(db_session: AsyncSession, world: World) -> None:
    issue = await _issue(db_session, world, private=True)

    details = (("attr", "status_id", "1", "2"),)
    await write_for_event(
        db_session, IssueEvent("updated", issue, world.users["actor"], None, IssueSnapshot.of(issue), details)
    )
    await db_session.commit()

    assert await _notified(db_session, issue) == world.ids("kept", "boss")


async def test_a_private_note_notifies_no_held_back_admin_agent(db_session: AsyncSession, world: World) -> None:
    issue = await _issue(db_session, world, private=False)

    await _comment(db_session, world, issue, private=True)

    assert await _notified(db_session, issue) == world.ids("kept", "boss")


async def test_a_public_comment_still_reaches_the_held_back_agent_by_its_own_role(
    db_session: AsyncSession, world: World
) -> None:
    issue = await _issue(db_session, world, private=False)

    await _comment(db_session, world, issue, private=False)

    assert await _notified(db_session, issue) == world.ids(*WATCHERS)


async def test_a_held_back_agent_hears_nothing_of_a_private_issue_its_person_may_not_see(
    db_session: AsyncSession, world: World
) -> None:
    # Assigned to the agent, so its own role shows it; but dana may not read it, and an
    # agent reads only what its person may (an issue assigned to the agent is not dana's own).
    issue = await _issue(db_session, world, private=True, assignee="held")

    details = (("attr", "status_id", "1", "2"),)
    await write_for_event(
        db_session, IssueEvent("updated", issue, world.users["actor"], None, IssueSnapshot.of(issue), details)
    )
    await db_session.commit()

    assert await _notified(db_session, issue) == world.ids("kept", "boss")


async def test_the_rule_does_not_depend_on_who_triggers_the_change(db_session: AsyncSession, world: World) -> None:
    issue = await _issue(db_session, world, private=True)
    held = world.users["held"]
    principal = acting_principal.ActingPrincipal(actor_id=held.id, on_behalf_of_id=world.id("dana"))

    details = (("attr", "status_id", "1", "2"),)
    with acting_principal.bound(principal):
        await write_for_event(db_session, IssueEvent("updated", issue, held, None, IssueSnapshot.of(issue), details))
    await db_session.commit()

    # The acting agent is dropped as the actor; the others are judged by the stored-account rule.
    assert await _notified(db_session, issue) == world.ids("kept", "boss")


# ---------------------------------------------------------------------------
# Reading the inbox
# ---------------------------------------------------------------------------


async def test_the_held_back_agents_inbox_leaves_out_rows_about_issues_it_cannot_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    hidden = await _issue(db_session, world, private=True)
    public = await _issue(db_session, world, private=False)
    # Rows written before the rule (or before the person was demoted).
    rows = {
        (who, issue.id): Notification(
            user_id=world.id(who),
            kind="status_change",
            reason="watching",
            project_id=world.project.id,
            issue_id=issue.id,
            group_key=group_key("status_change", issue.id),
        )
        for who in ("held", "kept")
        for issue in (hidden, public)
    }
    db_session.add_all(rows.values())
    await db_session.commit()

    held = _headers(world, "held")
    counts = await client.get("/api/v1/notifications/counts/", headers=held)
    assert counts.status_code == 200, counts.text
    assert counts.json()["total"] == 1
    assert counts.json()["by_kind"]["status_change"] == 1
    page = await client.get("/api/v1/notifications/", headers=held)
    assert [item["id"] for item in page.json()["items"]] == [rows[("held", public.id)].id]
    hidden_row = rows[("held", hidden.id)].id
    assert (await client.get(f"/api/v1/notifications/{hidden_row}/", headers=held)).status_code == 404

    by_project = await client.get(
        "/api/v1/notifications/counts/", headers=held, params={"project_key": world.project.key}
    )
    assert by_project.json()["total"] == 1
    bulk = await client.post("/api/v1/notifications/bulk/", headers=held, json={"action": "done", "ids": [hidden_row]})
    assert bulk.status_code == 200, bulk.text
    assert bulk.json() == {"updated": 0, "unread_count": 1}
    await db_session.refresh(rows[("held", hidden.id)])
    assert rows[("held", hidden.id)].done_at is None

    kept = await client.get("/api/v1/notifications/counts/", headers=_headers(world, "kept"))
    assert kept.json()["total"] == 2


async def test_the_held_back_agents_inbox_leaves_out_rows_about_private_notes_it_may_not_read(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    issue = await _issue(db_session, world, private=False)
    notes = []
    for private in (True, False):
        journal = Journal(
            issue_id=issue.id,
            project_id=world.project.id,
            user_id=world.id("actor"),
            notes="HBN note",
            is_private=private,
            sequence=len(notes) + 1,
        )
        db_session.add(journal)
        await db_session.flush()
        notes.append(journal)
    # A row written before the rule for each agent about the private note, and one for held about a public comment.
    for who, journal, kind in (
        ("held", notes[0], "comment"),
        ("kept", notes[0], "comment"),
        ("held", notes[1], "mention"),
    ):
        db_session.add(
            Notification(
                user_id=world.id(who),
                kind=kind,
                reason="watching",
                project_id=world.project.id,
                issue_id=issue.id,
                journal_id=journal.id,
                group_key=group_key(kind, issue.id),
            )
        )
    await db_session.commit()

    counts = await client.get("/api/v1/notifications/counts/", headers=_headers(world, "held"))
    assert counts.json()["total"] == 1
    assert counts.json()["by_kind"]["comment"] == 0
    kept = await client.get("/api/v1/notifications/counts/", headers=_headers(world, "kept"))
    assert kept.json()["by_kind"]["comment"] == 1


@pytest.mark.parametrize(("action", "done"), [("unread", False), ("undone", True)])
async def test_bulk_reactivation_only_changes_visible_rows(
    client: AsyncClient, db_session: AsyncSession, world: World, action: str, done: bool
) -> None:
    hidden = await _issue(db_session, world, private=True)
    public = await _issue(db_session, world, private=False)
    now = utcnow()
    done_at = now if done else None
    hidden_row = _inbox_row(world, hidden, read_at=now, done_at=done_at)
    public_row = _inbox_row(world, public, read_at=now, done_at=done_at)
    db_session.add_all([hidden_row, public_row])
    await db_session.commit()

    url = "/api/v1/notifications/bulk/"
    headers = _headers(world, "held")
    response = await client.post(url, headers=headers, json={"action": action, "ids": [hidden_row.id]})
    assert response.status_code == 200 and response.json()["updated"] == 0, response.text
    response = await client.post(
        url, headers=headers, json={"action": action, "filter": {"state": "all", "project_key": world.project.key}}
    )
    assert response.status_code == 200 and response.json()["updated"] == 1, response.text
    await db_session.refresh(hidden_row)
    await db_session.refresh(public_row)
    assert (hidden_row.read_at, hidden_row.done_at) == (now, done_at)
    assert (public_row.read_at, public_row.done_at) == (now if done else None, None)


@pytest.mark.serial
@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_mcp_inbox_respects_both_person_visibility_and_key_scope(db_session: AsyncSession, world: World) -> None:
    other_project = ProjectFactory.build(key="HBNO", is_public=False)
    db_session.add(other_project)
    await db_session.flush()
    role = (await db_session.scalars(select(Role).where(Role.name == "HBN Reader"))).one()
    for who in ("held", "dana"):
        await _member(db_session, other_project, world.users[who], role)
    other = await _issue(db_session, replace(world, project=other_project), private=False)
    visible = await _issue(db_session, world, private=False)
    hidden = await _issue(db_session, world, private=True)
    visible_row, hidden_row, outside_row = [_inbox_row(world, issue) for issue in (visible, hidden, other)]
    db_session.add_all([visible_row, hidden_row, outside_row])
    _, raw = await ApiKeyService().create_key(
        db_session, world.id("held"), "hbn-scoped", scopes={"projects": [world.project.key]}, check_scope_access=False
    )
    await db_session.commit()

    mcp_raw_key_var.set(world.keys["held"])
    listed = (await specivo_notifications()).splitlines()
    assert any(line.startswith(f"#{outside_row.id} ") for line in listed)
    mcp_raw_key_var.set(raw)
    listed = [line for line in (await specivo_notifications()).splitlines() if line.startswith("#")]
    assert len(listed) == 1 and listed[0].startswith(f"#{visible_row.id} ")
    assert (await specivo_notifications(op="count")).startswith("Unread notifications: 1\n")

    ids = [row.id for row in (visible_row, hidden_row, outside_row)]
    assert await specivo_notifications(op="read", ids=ids) == "Marked 1 notification read. Unread now: 0."
    assert await specivo_notifications(op="done", ids=ids) == "Marked 1 notification done. Unread now: 0."
    for row in (visible_row, hidden_row, outside_row):
        await db_session.refresh(row)
    assert visible_row.read_at is not None and visible_row.done_at is not None
    assert (hidden_row.read_at, hidden_row.done_at, outside_row.read_at, outside_row.done_at) == (None,) * 4


@pytest.mark.serial
@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_mcp_inbox_updates_after_the_person_is_demoted_in_the_same_session(
    db_session: AsyncSession, world: World
) -> None:
    visible = await _issue(db_session, world, private=False)
    hidden = await _issue(db_session, world, private=True)
    db_session.add_all([_inbox_row(world, visible), _inbox_row(world, hidden)])
    person = world.users["dana"]
    person.is_admin = True
    await db_session.commit()

    mcp_raw_key_var.set(world.keys["held"])
    assert (await specivo_notifications(op="count")).startswith("Unread notifications: 2\n")
    session_query = select(AgentSession.id).where(AgentSession.user_id == world.id("held"))
    session_id = (await db_session.scalars(session_query)).one()
    person.is_admin = False
    await db_session.commit()

    assert (await specivo_notifications(op="count")).startswith("Unread notifications: 1\n")
    assert (await db_session.scalars(session_query)).one() == session_id


# ---------------------------------------------------------------------------
# The admin user page
# ---------------------------------------------------------------------------


async def test_the_admin_page_says_when_an_agent_is_held_back(client: AsyncClient, world: World) -> None:
    from tests.integration.test_email_change_web import Browser

    browser = Browser(client)
    await browser.sign_in(world.users["boss"].login)

    page = await browser.get(f"/admin/users/{world.id('held')}/")
    assert page.status_code == 200
    assert 'data-testid="admin-held-back"' in page.text

    page = await browser.get(f"/admin/users/{world.id('kept')}/")
    assert page.status_code == 200
    assert 'data-testid="admin-held-back"' not in page.text


async def test_the_admin_page_holds_back_an_agent_of_an_inactive_admin(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from tests.integration.test_email_change_web import Browser

    admin = AdminUserFactory.build(login="hbn_other_admin", status="active")
    db_session.add(admin)
    world.users["boss"].status = "locked"
    await db_session.commit()
    browser = Browser(client)
    await browser.sign_in(admin.login)

    page = await browser.get(f"/admin/users/{world.id('kept')}/")
    assert page.status_code == 200
    assert 'data-testid="admin-held-back"' in page.text
