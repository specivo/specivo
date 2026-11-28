"""The issue page's Attachments tab: the upload zone is always open, for those who may add files.

The zone shows without a toggle to a reader the upload endpoint accepts
(``edit_issues`` / ``add_issue_notes``, or an admin) and not at all to one it
refuses. Either way the list and the empty-state line are there, and the tab
has no Upload button any more.
"""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

KEY = "ATTZ"
ZONE = 'data-testid="attachments-upload-zone"'


@pytest_asyncio.fixture
async def issue(db_session: AsyncSession) -> Issue:
    clear_role_cache(db_session)
    project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="Attachment zone", is_public=False)
    db_session.add(project)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    status = StatusFactory.build(name=f"{KEY} New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name=f"{KEY} Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{KEY} Normal", position=1)
    db_session.add_all([tracker, priority])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        subject="Logo files",
    )
    db_session.add(issue)
    await db_session.commit()
    yield issue
    clear_role_cache(db_session)


async def _member(db: AsyncSession, issue: Issue, login: str, permissions: list[str]) -> User:
    user = UserFactory.build(login=login, status="active")
    role = Role(name=f"{KEY} {login}", permissions=permissions, builtin=0, issues_visibility="all")
    db.add_all([user, role])
    await db.flush()
    member = Member(user_id=user.id, project_id=issue.project_id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return user


async def _tab(client: AsyncClient, issue: Issue, user: User | None = None) -> str:
    cookies = {"access_token": _make_access_token(user, get_settings())} if user else None
    resp = await client.get(f"/partials/issues/{issue.display_key}/attachments/", cookies=cookies)
    assert resp.status_code == 200, resp.text
    return resp.text


async def test_admin_sees_the_zone_open_without_an_upload_button(admin_client: AsyncClient, issue: Issue) -> None:
    html = await _tab(admin_client, issue)

    assert ZONE in html
    zone = html[html.index(ZONE) - 400 : html.index(ZONE) + 600]
    assert 'role="button"' in zone
    assert 'tabindex="0"' in zone
    assert 'aria-label="Attach files"' in zone
    assert "@keydown.enter.prevent" in zone
    assert "@keydown.space.prevent" in zone
    # No toggle: the zone is not hidden behind showUpload and the button is gone.
    assert "showUpload" not in html
    assert re.search(r"</svg>\s*Upload\s*</button>", html) is None
    assert 'data-testid="attachments-file-input"' in html
    assert 'data-testid="attachments-empty"' in html


@pytest.mark.parametrize("permission", ["edit_issues", "add_issue_notes"])
async def test_a_member_who_may_add_files_sees_the_zone(
    client: AsyncClient, db_session: AsyncSession, issue: Issue, permission: str
) -> None:
    user = await _member(db_session, issue, f"attz-{permission}", ["view_issues", permission])

    assert ZONE in await _tab(client, issue, user)


async def test_a_reader_who_may_not_add_files_sees_the_list_only(
    client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    author = await _member(db_session, issue, "attz-author", ["view_issues", "edit_issues"])
    db_session.add(
        Attachment(
            container_type="Issue",
            container_id=issue.id,
            filename="brand-guide.pdf",
            disk_filename="brand-guide-abcdef.pdf",
            filesize=10,
            content_type="application/pdf",
            author_id=author.id,
        )
    )
    await db_session.commit()
    reader = await _member(db_session, issue, "attz-reader", ["view_issues"])

    html = await _tab(client, issue, reader)

    assert "brand-guide.pdf" in html
    assert ZONE not in html
    assert 'data-testid="attachments-file-input"' not in html
    assert "showUpload" not in html


async def test_add_issues_shows_the_zone_on_ones_own_issue_only(
    client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    reporter = await _member(db_session, issue, "attz-reporter", ["view_issues", "add_issues"])

    assert ZONE not in await _tab(client, issue, reporter)

    issue.author_id = reporter.id
    await db_session.commit()
    clear_role_cache(db_session)

    assert ZONE in await _tab(client, issue, reporter)
