"""The board fragments behind the live project board and the live sprint board.

``GET /partials/projects/{key}/issues/board/`` and
``GET /partials/projects/{key}/sprints/{id}/board/`` render the board content
for the page's query string. Checked here:

- parity: the fragment is the board the page renders, for the same reader and
  query string (filters, ``board_per_col``, column offsets);
- permissions: a member sees the board; a member whose role sees only their
  own issues gets only those; a user without access and a request without a
  session get what the page gives them (404, the login redirect);
- the ``changed`` chip names the person who made the latest change, labels a
  service account as automation, leaves out a person the reader may not list,
  says nothing about the reader's own change, and never renders for an issue
  the reader cannot see; at most 50 ids are read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.lookup_cache import invalidate_lookups
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.workflow import WorkflowTransition
from specivo.schemas.issue import IssueUpdate
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.web.boards import MAX_CHANGED_IDS, parse_changed_ids
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_issue_svc = IssueService()


@dataclass
class World:
    project: Project
    other: Project
    sprint: Sprint
    new: IssueStatus
    doing: IssueStatus
    alice: User  # member, sees every issue
    bob: User  # member, sees only his own issues
    carol: User  # member of another project only
    bot: User  # service account, member
    admin: User  # not a member anywhere: alice may not list him
    shared: Issue  # by alice, in the sprint
    bobs: Issue  # by bob, in the sprint
    backlog: Issue  # by alice, no sprint


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _norm(html: str) -> str:
    return " ".join(html.split())


async def _project(db: AsyncSession, key: str) -> Project:
    project = ProjectFactory.build(key=key, identifier=key.lower(), name=f"Project {key}", is_public=False)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    await db.flush()
    return project


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def _issue(
    db: AsyncSession, w: dict, project: Project, author: User, subject: str, *, sprint: Sprint | None
) -> Issue:
    seq = (
        await db.execute(
            select(func.coalesce(func.max(Issue.sequence_number), 0)).where(Issue.project_id == project.id)
        )
    ).scalar_one()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=seq + 1,
        tracker_id=w["tracker"].id,
        status_id=w["new"].id,
        priority_id=w["priority"].id,
        author_id=author.id,
        assigned_to_id=None,
        subject=subject,
        is_private=False,
        sprint_id=sprint.id if sprint else None,
    )
    db.add(issue)
    project.issue_sequence = seq + 1
    await db.flush()
    return issue


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    alice = UserFactory.build(login="lbf_alice", display_name="Alice Lane", status="active")
    bob = UserFactory.build(login="lbf_bob", display_name="Bob Reed", status="active")
    carol = UserFactory.build(login="lbf_carol", display_name="Carol Stone", status="active")
    bot = ServiceAccountFactory.build(login="lbf_bot", display_name="Release Bot", status="active")
    admin = AdminUserFactory.build(login="lbf_admin", display_name="Hidden Admin", status="active")
    db.add_all([alice, bob, carol, bot, admin])
    await db.flush()

    new = StatusFactory.build(name="LBF New", position=901, category="backlog")
    doing = StatusFactory.build(name="LBF Doing", position=902, category="active")
    db.add_all([new, doing])
    await db.flush()
    tracker = TrackerFactory.build(name="LBF Task", default_status_id=new.id)
    priority = PriorityFactory.build(name="LBF Normal", position=901, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()

    project = await _project(db, "LBF")
    other = await _project(db, "LBFO")
    sees_all = Role(
        name="LBF All",
        permissions=["view_issues", "edit_issues"],
        builtin=0,
        issues_visibility="all",
        users_visibility="members_of_visible_projects",
    )
    sees_own = Role(
        name="LBF Own",
        permissions=["view_issues", "edit_issues"],
        builtin=0,
        issues_visibility="own",
        users_visibility="members_of_visible_projects",
    )
    db.add_all([sees_all, sees_own])
    await db.flush()
    # Allow the move whatever workflow rows the database holds (an E2E run seeds some).
    db.add_all(
        [
            WorkflowTransition(tracker_id=tracker.id, role_id=role.id, old_status_id=new.id, new_status_id=doing.id)
            for role in (sees_all, sees_own)
        ]
    )
    await _join(db, alice, project, sees_all)
    await _join(db, bot, project, sees_all)
    await _join(db, bob, project, sees_own)
    await _join(db, carol, other, sees_all)

    sprint = Sprint(project_id=project.id, name="LBF Sprint 1", status="active")
    db.add(sprint)
    await db.flush()

    lookups = {"tracker": tracker, "priority": priority, "new": new}
    shared = await _issue(db, lookups, project, alice, "Shared card", sprint=sprint)
    bobs = await _issue(db, lookups, project, bob, "Bob card", sprint=sprint)
    backlog = await _issue(db, lookups, project, alice, "Backlog card", sprint=None)
    await db.commit()
    invalidate_lookups()
    clear_role_cache(db)
    yield World(project, other, sprint, new, doing, alice, bob, carol, bot, admin, shared, bobs, backlog)
    invalidate_lookups()
    clear_role_cache(db)


def _board_url(w: World, query: str = "") -> str:
    return f"/partials/projects/{w.project.key}/issues/board/" + (f"?{query}" if query else "")


def _sprint_url(w: World, query: str = "") -> str:
    return f"/partials/projects/{w.project.key}/sprints/{w.sprint.id}/board/" + (f"?{query}" if query else "")


async def _set_status(db: AsyncSession, issue: Issue, status: IssueStatus, actor: User) -> None:
    await db.refresh(issue)
    await _issue_svc.update_with_journal(
        db, issue, IssueUpdate(status_id=status.id, lock_version=issue.lock_version), actor
    )
    await db.commit()


def _chip(html: str, issue: Issue) -> str | None:
    """The chip text on *issue*'s card, or None when the card has none (or is absent)."""
    card = re.search(rf'<a [^>]*data-issue-id="{issue.id}"[^>]*>(.*?)</a>', html, re.S)
    if card is None:
        return None
    chip = re.search(r'<div class="sp-live-chip">(.*?)</div>', card.group(1), re.S)
    return chip.group(1).strip() if chip else None


# ---------------------------------------------------------------------------
# Parity with the pages
# ---------------------------------------------------------------------------


async def test_project_board_fragment_is_the_board_the_page_renders(client: AsyncClient, world: World) -> None:
    w = world
    query = "view=board&board_per_col=5&status=open"
    page = await client.get(f"/projects/{w.project.key}/issues/?{query}", cookies=_cookie(w.alice))
    fragment = await client.get(_board_url(w, query), cookies=_cookie(w.alice))
    assert page.status_code == 200 and fragment.status_code == 200
    assert fragment.headers["cache-control"] == "no-store"
    assert "<html" not in fragment.text and 'class="sp-live-board"' not in fragment.text
    assert _norm(fragment.text) in _norm(page.text)
    for issue in (w.shared, w.bobs, w.backlog):
        assert f'data-issue-id="{issue.id}"' in fragment.text
    # The page wires the live component to this fragment and the project topic.
    assert 'x-data="liveBoard"' in page.text
    assert f'data-topic="project:{w.project.key}"' in page.text
    assert f"/partials/projects/{w.project.key}/issues/board/?" in page.text


async def test_sprint_board_fragment_is_the_board_the_page_renders(client: AsyncClient, world: World) -> None:
    w = world
    page = await client.get(f"/projects/{w.project.key}/sprints/{w.sprint.id}/board/", cookies=_cookie(w.alice))
    fragment = await client.get(_sprint_url(w), cookies=_cookie(w.alice))
    assert page.status_code == 200 and fragment.status_code == 200
    assert _norm(fragment.text) in _norm(page.text)
    assert f'data-issue-id="{w.shared.id}"' in fragment.text
    assert f'data-issue-id="{w.bobs.id}"' in fragment.text
    assert f'data-issue-id="{w.backlog.id}"' not in fragment.text
    assert f'data-sprint-id="{w.sprint.id}"' in page.text


async def test_the_fragment_keeps_the_filters_and_column_pages_without_the_changed_ids(
    client: AsyncClient, world: World
) -> None:
    w = world
    resp = await client.get(
        _board_url(w, f"view=board&board_per_col=5&tracker_id={w.shared.tracker_id}&changed={w.shared.id}"),
        cookies=_cookie(w.alice),
    )
    assert resp.status_code == 200
    assert f'data-issue-id="{w.shared.id}"' in resp.text
    # The board's own links come from the page's query string, never the live parameter.
    assert "changed=" not in resp.text


async def test_an_empty_board_still_renders_its_content(client: AsyncClient, world: World) -> None:
    w = world
    resp = await client.get(_board_url(w, "view=board&tracker_id=999999"), cookies=_cookie(w.alice))
    assert resp.status_code == 200
    assert 'class="sp-board-inner" data-board-ids=""' in resp.text
    assert "No issues found" in resp.text
    page = await client.get(f"/projects/{w.project.key}/issues/?view=board&tracker_id=999999", cookies=_cookie(w.alice))
    assert 'x-data="liveBoard"' in page.text


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


async def test_a_member_who_sees_only_own_issues_gets_only_those(client: AsyncClient, world: World) -> None:
    w = world
    for url in (_board_url(w, f"view=board&changed={w.shared.id}"), _sprint_url(w, f"changed={w.shared.id}")):
        resp = await client.get(url, cookies=_cookie(w.bob))
        assert resp.status_code == 200, url
        assert f'data-issue-id="{w.bobs.id}"' in resp.text
        assert f'data-issue-id="{w.shared.id}"' not in resp.text
        assert w.shared.subject not in resp.text and w.shared.display_key not in resp.text
        assert str(w.shared.id) not in re.findall(r'data-board-ids="([^"]*)"', resp.text)[0].split(",")


async def test_a_user_without_access_gets_not_found(client: AsyncClient, world: World) -> None:
    w = world
    for url in (_board_url(w, "view=board"), _sprint_url(w)):
        resp = await client.get(url, cookies=_cookie(w.carol))
        assert resp.status_code == 404, url
        assert w.shared.subject not in resp.text


async def test_a_request_without_a_session_is_sent_to_the_login_page(client: AsyncClient, world: World) -> None:
    w = world
    for url in (_board_url(w, "view=board"), _sprint_url(w)):
        resp = await client.get(url)
        assert resp.status_code == 302, url
        assert "/login/" in resp.headers["location"]


async def test_a_sprint_of_another_project_is_not_found(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    foreign = Sprint(project_id=w.other.id, name="LBFO Sprint", status="active")
    db_session.add(foreign)
    await db_session.commit()
    resp = await client.get(f"/partials/projects/{w.project.key}/sprints/{foreign.id}/board/", cookies=_cookie(w.alice))
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# The changed chip
# ---------------------------------------------------------------------------


async def test_the_chip_names_the_person_who_moved_the_card(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _set_status(db_session, w.bobs, w.doing, w.bob)
    for url in (_board_url(w, f"view=board&changed={w.bobs.id}"), _sprint_url(w, f"changed={w.bobs.id}")):
        resp = await client.get(url, cookies=_cookie(w.alice))
        assert resp.status_code == 200
        assert _chip(resp.text, w.bobs) == "Bob Reed moved this to LBF Doing"
        assert f'data-live-announce="{w.bobs.display_key} moved to LBF Doing by Bob Reed"' in resp.text
        # Cards that were not asked about carry no chip.
        assert _chip(resp.text, w.shared) is None


async def test_the_chip_labels_a_service_account_as_automation(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _set_status(db_session, w.shared, w.doing, w.bot)
    resp = await client.get(_board_url(w, f"view=board&changed={w.shared.id}"), cookies=_cookie(w.alice))
    assert _chip(resp.text, w.shared) == "Release Bot (automation) moved this to LBF Doing"


async def test_the_chip_leaves_out_a_person_the_reader_may_not_list(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _set_status(db_session, w.shared, w.doing, w.admin)
    resp = await client.get(_sprint_url(w, f"changed={w.shared.id}"), cookies=_cookie(w.alice))
    assert _chip(resp.text, w.shared) == "Moved to LBF Doing"
    assert "Hidden Admin" not in resp.text and w.admin.login not in resp.text


async def test_an_update_that_is_not_a_move_says_updated(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await db_session.refresh(w.shared)
    await _issue_svc.update_with_journal(
        db_session, w.shared, IssueUpdate(subject="Shared card renamed", lock_version=w.shared.lock_version), w.bob
    )
    await db_session.commit()
    resp = await client.get(_board_url(w, f"view=board&changed={w.shared.id}"), cookies=_cookie(w.alice))
    assert _chip(resp.text, w.shared) == "Bob Reed updated this"


async def test_an_issue_without_changes_names_its_author(client: AsyncClient, world: World) -> None:
    w = world
    resp = await client.get(_board_url(w, f"view=board&changed={w.bobs.id}"), cookies=_cookie(w.alice))
    assert _chip(resp.text, w.bobs) == "Bob Reed created this"


async def test_the_readers_own_change_gets_no_chip(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    await _set_status(db_session, w.shared, w.doing, w.alice)
    resp = await client.get(_board_url(w, f"view=board&changed={w.shared.id}"), cookies=_cookie(w.alice))
    assert f'data-issue-id="{w.shared.id}"' in resp.text
    assert _chip(resp.text, w.shared) is None


async def test_no_chip_and_no_data_for_an_issue_that_became_private(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    # Bob sees his own issues only; Alice's issue goes private and moves: nothing about it reaches Bob.
    await db_session.refresh(w.shared)
    # Alice's role cannot set privacy: the flag is set directly, the move goes through the service.
    w.shared.is_private = True
    await db_session.flush()
    await _issue_svc.update_with_journal(
        db_session,
        w.shared,
        IssueUpdate(status_id=w.doing.id, lock_version=w.shared.lock_version),
        w.alice,
    )
    await db_session.commit()
    for url in (_board_url(w, f"view=board&changed={w.shared.id}"), _sprint_url(w, f"changed={w.shared.id}")):
        resp = await client.get(url, cookies=_cookie(w.bob))
        assert resp.status_code == 200
        assert f'data-issue-id="{w.shared.id}"' not in resp.text
        assert w.shared.display_key not in resp.text and "Alice Lane" not in resp.text


async def test_at_most_fifty_changed_ids_are_read(client: AsyncClient, world: World) -> None:
    w = world
    ids = list(range(1_000_000, 1_000_000 + MAX_CHANGED_IDS + 10))
    resp = await client.get(
        _board_url(w, "view=board&changed=" + ",".join(map(str, [*ids, w.bobs.id]))), cookies=_cookie(w.alice)
    )
    assert resp.status_code == 200
    # The issue's id comes after the first 50 ids: it gets no chip.
    assert _chip(resp.text, w.bobs) is None


@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
async def test_parse_changed_ids() -> None:
    assert parse_changed_ids("") == []
    assert parse_changed_ids("3, 1,3,x,-2,0,,99999999999,4") == [3, 1, 4]
    assert parse_changed_ids(",".join(str(i) for i in range(1, 80))) == list(range(1, MAX_CHANGED_IDS + 1))
    assert len(parse_changed_ids("1," * 100_000)) == 1


async def test_a_service_account_the_reader_may_not_list_is_still_labelled_as_automation(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    hidden_bot = ServiceAccountFactory.build(login="lbf_hidden_bot", display_name="Hidden Bot", status="active")
    db_session.add(hidden_bot)
    await db_session.flush()
    # A member of the other project only: Alice may not list it.
    other_role = (await db_session.execute(select(Role).where(Role.name == "LBF All"))).scalar_one()
    await _join(db_session, hidden_bot, w.other, other_role)
    await db_session.commit()
    clear_role_cache(db_session)
    # A subject change: no workflow rule applies to an actor without a role in LBF.
    await db_session.refresh(w.shared)
    await _issue_svc.update_with_journal(
        db_session, w.shared, IssueUpdate(subject="Renamed by a bot", lock_version=w.shared.lock_version), hidden_bot
    )
    await db_session.commit()
    resp = await client.get(_board_url(w, f"view=board&changed={w.shared.id}"), cookies=_cookie(w.alice))
    assert _chip(resp.text, w.shared) == "Automation updated this"
    assert "Hidden Bot" not in resp.text and hidden_bot.login not in resp.text


async def test_the_created_chip_leaves_out_an_author_the_reader_may_not_list(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _issue(
        db_session, await _lookups_of(db_session, w), w.project, w.admin, "Created by a hidden author", sprint=None
    )
    await db_session.commit()
    resp = await client.get(_board_url(w, f"view=board&changed={issue.id}"), cookies=_cookie(w.alice))
    assert _chip(resp.text, issue) == "Created"
    assert "Hidden Admin" not in resp.text


async def _lookups_of(db: AsyncSession, w: World) -> dict:
    shared = await db.get(Issue, w.shared.id)
    assert shared is not None
    return {
        "tracker": SimpleNamespace(id=shared.tracker_id),
        "priority": SimpleNamespace(id=shared.priority_id),
        "new": w.new,
    }


async def test_anonymous_visitors_get_the_board_without_live_updates(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    w.project.is_public = True
    await db_session.flush()
    await set_anonymous_permissions(db_session, w.project, [Permission.VIEW_ISSUES], w.admin)
    await set_anonymous_access_enabled(db_session, True, w.admin, confirmed_projects=[w.project.key])
    await db_session.commit()
    clear_role_cache(db_session)

    page = await client.get(f"/projects/{w.project.key}/issues/?view=board")
    assert page.status_code == 200, page.text[:300]
    assert f'data-issue-id="{w.shared.id}"' in page.text
    assert 'x-data="liveBoard"' not in page.text
    assert "data-fragment-url" not in page.text and "data-user-id" not in page.text
    # The fragment needs a session.
    resp = await client.get(_board_url(w, "view=board"))
    assert resp.status_code == 302


async def test_plural_forms_cover_every_category_of_the_language() -> None:
    from specivo.core.i18n import activate, deactivate
    from specivo.web.boards import plural_forms

    assert plural_forms("%(num)s change", "%(num)s changes") == {"one": "%(num)s change", "other": "%(num)s changes"}
    activate("ru")
    try:
        assert {"one", "few", "many", "other"} <= set(plural_forms("%(num)s change", "%(num)s changes"))
    finally:
        deactivate()
