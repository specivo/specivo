"""Moving a card between lanes of an issue board.

- The board offers a card only the lanes the workflow lets this reader move
  it to (``data-allowed``); a reader without edit_issues, or an anonymous
  visitor, gets no movable cards.
- The move is the normal issue update: the server checks the workflow again
  (a forbidden lane is refused), the lock version, and the field rules; it
  journals the change and publishes the live event.
- A status that needs a field opens the edit form with that status chosen.
"""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.lookup_cache import invalidate_lookups
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition
from specivo.realtime.envelope import MessageType
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.services.workflow_service import WorkflowService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

KEY = "BMV"


class World:
    project: Project
    sprint: Sprint
    new: IssueStatus
    doing: IssueStatus
    done: IssueStatus
    editor: User
    viewer: User
    tracker_id: int
    issue: Issue


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    w = World()
    w.editor = UserFactory.build(login="bmv_editor", status="active")
    w.viewer = UserFactory.build(login="bmv_viewer", status="active")
    db.add_all([w.editor, w.viewer])
    w.new = StatusFactory.build(name="BMV New", position=971, category="backlog")
    w.doing = StatusFactory.build(name="BMV Doing", position=972, category="active")
    w.done = StatusFactory.build(name="BMV Done", position=973, category="done")
    db.add_all([w.new, w.doing, w.done])
    await db.flush()
    tracker = TrackerFactory.build(name="BMV Task", default_status_id=w.new.id)
    priority = PriorityFactory.build(name="BMV Normal", position=971)
    w.project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="Board moves", is_public=False)
    db.add_all([tracker, priority, w.project])
    await db.flush()
    w.tracker_id = tracker.id
    db.add(EnabledModule(project_id=w.project.id, name="issue_tracking"))
    editor_role = Role(
        name="BMV Editor", permissions=["view_issues", "edit_issues"], builtin=0, issues_visibility="all"
    )
    viewer_role = Role(name="BMV Viewer", permissions=["view_issues"], builtin=0, issues_visibility="all")
    db.add_all([editor_role, viewer_role])
    await db.flush()
    for user, role in ((w.editor, editor_role), (w.viewer, viewer_role)):
        member = Member(user_id=user.id, project_id=w.project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    # The workflow: New -> Doing only; Doing -> Done.
    db.add_all(
        [
            WorkflowTransition(
                tracker_id=tracker.id, role_id=editor_role.id, old_status_id=w.new.id, new_status_id=w.doing.id
            ),
            WorkflowTransition(
                tracker_id=tracker.id, role_id=editor_role.id, old_status_id=w.doing.id, new_status_id=w.done.id
            ),
        ]
    )
    w.sprint = Sprint(project_id=w.project.id, name="BMV Sprint", status="active")
    db.add(w.sprint)
    await db.flush()
    w.issue = IssueFactory.build(
        project_id=w.project.id,
        project_key=KEY,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=w.new.id,
        priority_id=priority.id,
        author_id=w.editor.id,
        subject="Card to move",
        is_private=False,
        sprint_id=w.sprint.id,
    )
    db.add(w.issue)
    w.project.issue_sequence = 1
    await db.commit()
    await WorkflowService().invalidate_cache()
    invalidate_lookups()
    clear_role_cache(db)
    yield w
    await WorkflowService().invalidate_cache()
    invalidate_lookups()
    clear_role_cache(db)


def _card(html: str, issue: Issue) -> str:
    match = re.search(rf'<a [^>]*data-issue-id="{issue.id}"[^>]*>', html, re.S)
    assert match, "card not rendered"
    return match.group(0)


async def test_the_board_offers_only_the_lanes_the_workflow_allows(client: AsyncClient, world: World) -> None:
    w = world
    for url in (f"/projects/{KEY}/issues/?view=board&status=all", f"/projects/{KEY}/sprints/{w.sprint.id}/board/"):
        page = await client.get(url, cookies=_cookie(w.editor))
        assert page.status_code == 200
        card = _card(page.text, w.issue)
        assert f'data-allowed="{w.doing.id}"' in card
        assert f'data-issue-key="{KEY}-1"' in card and 'data-lock-version="' in card
        assert 'class="kanban-move-btn"' in page.text and "data-dnd-i18n" in page.text
    # The lane endpoint and the live fragment render the same.
    lane = await client.get(
        f"/partials/projects/{KEY}/issues/board/lanes/{w.new.id}/?status=all",
        cookies=_cookie(w.editor),
        headers={"HX-Request": "true"},
    )
    assert f'data-allowed="{w.doing.id}"' in _card(lane.text, w.issue)
    fragment = await client.get(f"/partials/projects/{KEY}/issues/board/?status=all", cookies=_cookie(w.editor))
    assert f'data-allowed="{w.doing.id}"' in _card(fragment.text, w.issue)


async def test_a_reader_who_may_not_edit_gets_no_movable_cards(client: AsyncClient, world: World) -> None:
    w = world
    page = await client.get(f"/projects/{KEY}/issues/?view=board&status=all", cookies=_cookie(w.viewer))
    assert page.status_code == 200
    assert "data-allowed" not in _card(page.text, w.issue)
    assert "kanban-move-btn" not in page.text and "data-dnd" not in page.text


async def test_moving_to_an_allowed_lane_is_an_ordinary_update(
    client: AsyncClient, db_session: AsyncSession, world: World, realtime_recorder
) -> None:
    w = world
    await db_session.refresh(w.issue)
    resp = await client.patch(
        f"/api/v1/issues/{KEY}-1/",
        json={"status_id": w.doing.id, "lock_version": w.issue.lock_version},
        headers=_bearer(w.editor),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"]["id"] == w.doing.id
    detail = (
        await db_session.execute(
            select(JournalDetail)
            .join(Journal, Journal.id == JournalDetail.journal_id)
            .where(Journal.issue_id == w.issue.id, JournalDetail.prop_key == "status_id")
        )
    ).scalar_one()
    assert (detail.old_value, detail.new_value) == (str(w.new.id), str(w.doing.id))
    events = [e for e in realtime_recorder.flush() if e.type == MessageType.ISSUE_UPDATED]
    assert events and "status_id" in events[-1].payload["changed"]

    # The board now offers the next step only.
    page = await client.get(f"/projects/{KEY}/issues/?view=board&status=all", cookies=_cookie(w.editor))
    assert f'data-allowed="{w.done.id}"' in _card(page.text, w.issue)


async def test_a_forbidden_lane_and_a_stale_lock_are_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await db_session.refresh(w.issue)
    denied = await client.patch(
        f"/api/v1/issues/{KEY}-1/",
        json={"status_id": w.done.id, "lock_version": w.issue.lock_version},
        headers=_bearer(w.editor),
    )
    assert denied.status_code == 422
    assert denied.json()["errors"][0]["code"] == "workflow_transition_denied"
    stale = await client.patch(
        f"/api/v1/issues/{KEY}-1/",
        json={"status_id": w.doing.id, "lock_version": w.issue.lock_version + 5},
        headers=_bearer(w.editor),
    )
    assert stale.status_code == 409
    forbidden = await client.patch(
        f"/api/v1/issues/{KEY}-1/",
        json={"status_id": w.doing.id, "lock_version": w.issue.lock_version},
        headers=_bearer(w.viewer),
    )
    assert forbidden.status_code == 403
    await db_session.refresh(w.issue)
    assert w.issue.status_id == w.new.id


async def test_a_required_field_sends_the_reader_to_the_edit_form(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    role_id = (await db_session.execute(select(Role.id).where(Role.name == "BMV Editor"))).scalar_one()
    db_session.add(
        WorkflowFieldRule(
            tracker_id=w.tracker_id, role_id=role_id, status_id=w.doing.id, field_name="due_date", rule="required"
        )
    )
    await db_session.commit()
    await db_session.refresh(w.issue)
    resp = await client.patch(
        f"/api/v1/issues/{KEY}-1/",
        json={"status_id": w.doing.id, "lock_version": w.issue.lock_version},
        headers=_bearer(w.editor),
    )
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["code"] == "workflow_field_required"

    form = await client.get(f"/issue/{KEY}-1/edit/?status_id={w.doing.id}", cookies=_cookie(w.editor))
    assert form.status_code == 200
    assert f"status_id: {w.doing.id}," in form.text
    assert 'data-testid="issue-form-status-preselected"' in form.text
    # An unknown status is not preselected.
    plain = await client.get(f"/issue/{KEY}-1/edit/?status_id=999999", cookies=_cookie(w.editor))
    assert f"status_id: {w.new.id}," in plain.text and "issue-form-status-preselected" not in plain.text


async def test_an_admin_may_move_a_card_to_any_other_lane(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    admin = AdminUserFactory.build(login="bmv_admin", status="active")
    db_session.add(admin)
    await db_session.commit()
    page = await client.get(f"/projects/{KEY}/issues/?view=board&status=all", cookies=_cookie(admin))
    allowed = re.search(r'data-allowed="([^"]*)"', _card(page.text, w.issue)).group(1).split(",")
    assert str(w.doing.id) in allowed and str(w.done.id) in allowed and str(w.new.id) not in allowed


async def test_an_anonymous_reader_gets_no_movable_cards(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    admin = AdminUserFactory.build(login="bmv_admin2", status="active")
    db_session.add(admin)
    w.project.is_public = True
    await db_session.flush()
    await set_anonymous_permissions(db_session, w.project, [Permission.VIEW_ISSUES], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[KEY])
    await db_session.commit()
    clear_role_cache(db_session)
    page = await client.get(f"/projects/{KEY}/issues/?view=board&status=all")
    assert page.status_code == 200
    assert "data-allowed" not in _card(page.text, w.issue) and "data-dnd" not in page.text
