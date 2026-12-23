"""The issue page's live indicator markup (``liveIssue``).

A signed-in reader gets the component with the issue's topic, their user id,
their announcement setting and the strings; a visitor without an account
gets none of it (no live updates, no topic to subscribe to). The behaviour
itself is covered by ``tests/e2e/test_live_issue.py``.
"""

from __future__ import annotations

import json
import re

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import EnabledModule, Project
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.permission_service import Permission
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_I18N = re.compile(r"data-i18n='([^']*)'")


@pytest_asyncio.fixture
async def public_issue(db_session: AsyncSession, admin_client: AsyncClient) -> tuple[Project, Issue]:
    """An issue in a public project that anonymous visitors may read."""
    admin = admin_client.state.user
    status = StatusFactory.build(name="LiveIssueNew", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="LiveIssueBug", default_status_id=status.id)
    priority = PriorityFactory.build(name="LiveIssueNormal", is_default=True, position=1)
    project = ProjectFactory.build(key="LIVEISS", identifier="liveiss", is_public=True)
    db_session.add_all([tracker, priority, project])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=admin.id,
        subject="Live indicator issue",
    )
    db_session.add(issue)
    await db_session.commit()
    return project, issue


async def test_a_signed_in_reader_gets_the_live_component(
    admin_client: AsyncClient, public_issue: tuple[Project, Issue]
) -> None:
    project, issue = public_issue
    resp = await admin_client.get(f"/issue/{issue.display_key}/")
    assert resp.status_code == 200
    html = resp.text
    assert 'x-data="liveIssue"' in html
    assert f'data-topic="issue:{issue.display_key}"' in html
    assert f'data-user-id="{admin_client.state.user.id}"' in html
    assert 'data-announce="true"' in html
    assert 'data-testid="live-issue-pill"' in html
    # One notice for every change: the pill; there is no separate "changed" banner.
    assert 'data-testid="live-issue-changed"' not in html
    assert f'href="/projects/{project.key}/"' in html
    assert 'class="sp-live-status"' in html
    i18n = json.loads(next(m for m in _I18N.findall(html) if "pillUnknown" in m))
    assert i18n["pill"]["one"] == "%(num)s new update. Show"
    assert i18n["pill"]["other"] == "%(num)s new updates. Show"
    assert i18n["pillChanged"] == "This issue was changed. Show the latest version"
    assert i18n["changedAnnounce"] == (
        "This issue was changed by someone else. Use Show the latest version to reload the page."
    )
    assert i18n["reloaded"] == "Showing the latest version of this issue."
    assert set(i18n) == {
        "pill",
        "pillUnknown",
        "pillAnnounce",
        "pillChanged",
        "changedAnnounce",
        "reloaded",
        "confirmActivity",
        "confirmReload",
    }


async def test_announcements_follow_the_readers_setting(
    db_session: AsyncSession, admin_client: AsyncClient, public_issue: tuple[Project, Issue]
) -> None:
    _project, issue = public_issue
    admin = admin_client.state.user
    admin.preferences = {"notifications": {"live_announcements": False}}
    await db_session.commit()
    resp = await admin_client.get(f"/issue/{issue.display_key}/")
    assert resp.status_code == 200
    assert 'data-announce="false"' in resp.text


async def test_an_anonymous_visitor_gets_no_live_component(
    db_session: AsyncSession, client: AsyncClient, admin_client: AsyncClient, public_issue: tuple[Project, Issue]
) -> None:
    project, issue = public_issue
    admin = admin_client.state.user
    await set_anonymous_permissions(db_session, project, [Permission.VIEW_ISSUES], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[project.key])
    await db_session.commit()

    resp = await client.get(f"/issue/{issue.display_key}/")
    assert resp.status_code == 200
    html = resp.text
    assert "Live indicator issue" in html  # the visitor does see the issue
    assert "liveIssue" not in html
    assert "data-topic=" not in html
    assert "live-issue-pill" not in html
    assert "live-issue-changed" not in html
    assert "sp-live-status" not in html
