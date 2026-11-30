"""``GET /api/v1/issues/{ref}/live-state/``: what changed since the issue page was rendered.

The issue page asks after its live updates reconnect. The answer counts the
history entries newer than ``since`` that the caller may read and did not
write, says whether someone else changed a field, and never reveals an entry
the caller may not read (private notes) or an issue the caller may not see.
The page and the activity fragment carry the values it is asked with.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.journal import ATTACHMENT_DETAIL, Journal, JournalDetail
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/issues/LVST-1/live-state/"


@dataclass
class World:
    reader: User  # view_issues only: no private notes
    privileged: User  # view_issues and view_private_notes
    other: User  # writes the entries
    outsider: User  # no membership
    issue: Issue
    project_id: int
    entries: list[Journal] = field(default_factory=list)


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="LVST New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="LVST Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="LVST Normal", position=1, is_default=True)
    project = ProjectFactory.build(key="LVST", identifier="lvst", is_public=False)
    db.add_all([tracker, priority, project])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    reader = UserFactory.build(login="lvst_reader", status="active")
    privileged = UserFactory.build(login="lvst_privileged", status="active")
    other = UserFactory.build(login="lvst_other", status="active")
    outsider = UserFactory.build(login="lvst_outsider", status="active")
    db.add_all([reader, privileged, other, outsider])
    await db.flush()
    for user, perms in (
        (reader, ["view_issues", "add_issue_notes"]),
        (privileged, ["view_issues", "view_private_notes"]),
        (other, ["view_issues", "add_issue_notes", "edit_issues"]),
    ):
        role = Role(name=f"LVST {user.login}", permissions=perms, builtin=0, issues_visibility="default")
        db.add(role)
        await db.flush()
        member = Member(user_id=user.id, project_id=project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=other.id,
        subject="LVST issue",
    )
    db.add(issue)
    await db.commit()
    return World(reader, privileged, other, outsider, issue, project.id)


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


async def _entry(
    db: AsyncSession,
    world: World,
    author: User,
    *,
    notes: str | None = None,
    private: bool = False,
    detail: tuple[str, str] | None = None,
) -> Journal:
    journal = Journal(
        issue_id=world.issue.id,
        project_id=world.project_id,
        user_id=author.id,
        sequence=len(world.entries) + 1,
        notes=notes,
        is_private=private,
    )
    db.add(journal)
    await db.flush()
    if detail is not None:
        prop, key = detail
        db.add(JournalDetail(journal_id=journal.id, property=prop, prop_key=key, old_value="1", new_value="2"))
    await db.commit()
    world.entries.append(journal)
    return journal


async def _state(client: AsyncClient, user: User, **params: object) -> dict:
    resp = await client.get(URL, params=params, headers=_auth(user))
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    return resp.json()


async def test_nothing_changed_reports_nothing(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    first = await _entry(db_session, world, world.other, notes="Before the page was rendered")
    state = await _state(client, world.reader, since=first.id, lock_version=world.issue.lock_version)
    assert state == {
        "lock_version": world.issue.lock_version,
        "newest_journal_id": first.id,
        "new_journal_ids": [],
        "new_journals": 0,
        "fields_changed": False,
    }


async def test_a_comment_by_someone_else_is_counted_and_an_own_one_is_not(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    first = await _entry(db_session, world, world.other, notes="Seen")
    mine = await _entry(db_session, world, world.reader, notes="My own, from another tab")
    theirs = await _entry(db_session, world, world.other, notes="New")
    state = await _state(client, world.reader, since=first.id, lock_version=world.issue.lock_version)
    assert state["new_journal_ids"] == [theirs.id]
    assert state["new_journals"] == 1
    assert state["newest_journal_id"] == theirs.id
    assert state["fields_changed"] is False
    assert mine.id < theirs.id


async def test_a_field_change_by_someone_else_changes_fields(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    change = await _entry(db_session, world, world.other, detail=("attr", "status_id"))
    state = await _state(client, world.reader, since=0)
    assert state["fields_changed"] is True
    assert state["new_journal_ids"] == [change.id]


async def test_files_and_relations_and_own_field_changes_change_no_fields(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await _entry(db_session, world, world.other, detail=(ATTACHMENT_DETAIL, "7"))
    await _entry(db_session, world, world.other, detail=("relation", "relates"))
    await _entry(db_session, world, world.reader, detail=("attr", "subject"))
    state = await _state(client, world.reader, since=0, lock_version=world.issue.lock_version)
    assert state["fields_changed"] is False
    assert state["new_journals"] == 2


async def test_a_private_note_counts_only_for_a_reader_of_private_notes(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    first = await _entry(db_session, world, world.other, notes="Public")
    note = await _entry(db_session, world, world.other, notes="Managers only", private=True)

    hidden = await _state(client, world.reader, since=first.id, lock_version=world.issue.lock_version)
    assert hidden["new_journal_ids"] == []
    assert hidden["new_journals"] == 0
    assert hidden["newest_journal_id"] == first.id
    assert hidden["fields_changed"] is False

    shown = await _state(client, world.privileged, since=first.id, lock_version=world.issue.lock_version)
    assert shown["new_journal_ids"] == [note.id]
    assert shown["newest_journal_id"] == note.id


async def test_a_made_up_lock_version_reveals_no_private_note(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A lock_version that differs is explained only by field changes, never by an entry the caller may not read."""
    first = await _entry(db_session, world, world.other, notes="Public")
    stale = world.issue.lock_version + 5
    before = await _state(client, world.reader, since=first.id, lock_version=stale)
    await _entry(db_session, world, world.other, notes="Managers only", private=True)
    after = await _state(client, world.reader, since=first.id, lock_version=stale)
    assert before == after


async def test_a_new_lock_version_without_history_changes_fields(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    rendered = world.issue.lock_version
    world.issue.done_ratio = 40  # as a parent follows its sub-issues: no history entry
    await db_session.commit()
    assert world.issue.lock_version != rendered
    state = await _state(client, world.reader, since=0, lock_version=rendered)
    assert state["fields_changed"] is True
    assert state["lock_version"] == world.issue.lock_version
    # Without a lock_version to compare, only history counts.
    assert (await _state(client, world.reader, since=0))["fields_changed"] is False


async def test_a_new_lock_version_explained_by_a_field_change_is_that_change(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    rendered = world.issue.lock_version
    world.issue.done_ratio = 40
    await db_session.commit()
    # The reader's own edit made the new lock_version: nothing to report.
    await _entry(db_session, world, world.reader, detail=("attr", "done_ratio"))
    state = await _state(client, world.reader, since=0, lock_version=rendered)
    assert state["fields_changed"] is False


async def test_an_issue_the_caller_may_not_see_is_not_found(
    client: AsyncClient, unauth_client: AsyncClient, world: World
) -> None:
    resp = await client.get(URL, params={"since": 0}, headers=_auth(world.outsider))
    assert resp.status_code == 404
    missing = await client.get("/api/v1/issues/LVST-99/live-state/", headers=_auth(world.reader))
    assert missing.status_code == 404
    assert (await unauth_client.get(URL)).status_code == 401


async def test_bad_parameters_are_refused(client: AsyncClient, world: World) -> None:
    for params in ({"since": -1}, {"since": 2**31}, {"lock_version": "x"}):
        resp = await client.get(URL, params=params, headers=_auth(world.reader))
        assert resp.status_code == 422, (params, resp.text)


async def test_the_page_and_the_activity_fragment_carry_the_baseline(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    public = await _entry(db_session, world, world.other, notes="Public")
    await _entry(db_session, world, world.other, notes="Managers only", private=True)
    lock = world.issue.lock_version
    marker = f'data-live-baseline data-journal-id="{public.id}" data-lock-version="{lock}"'
    page = await client.get("/issue/LVST-1/", headers=_auth(world.reader))
    assert page.status_code == 200
    assert marker in page.text
    fragment = await client.get("/partials/issues/LVST-1/activity/", headers=_auth(world.reader))
    assert fragment.status_code == 200
    assert marker in fragment.text
