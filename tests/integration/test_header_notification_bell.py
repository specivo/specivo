"""The notification bell in the page header, as the server renders it.

- The unread count is in every signed-in page's context (``header_notifications``,
  loaded once per full page next to the running timer), so the badge and the
  button's accessible name are right on the dashboard, a project page, an
  issue page and a wiki page without JavaScript.
- Read and done rows do not count; above 99 the badge says "99+"; at zero the
  badge is hidden and the name is plain "Notifications".
- The issue page marks the issue's rows read and its badge leaves them out.
- An anonymous visitor gets no bell and no count, on an error page too;
  an error page for a signed-in user keeps the count.
- Only a full ``GET`` counts: an htmx request and a ``POST`` skip the query.
- The user's ``live_announcements`` setting reaches the component.
- The bell is markup for the ``notificationBell`` component: no inline style
  or script, a real button that names the popup it opens.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled
from specivo.services.auth_service import _make_access_token
from specivo.services.wiki_service import WikiService
from specivo.web.deps import HEADER_NOTIFICATIONS_STATE_KEY, load_header_notifications
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_BELL = re.compile(r'<div class="dropdown sp-notif-bell"[^>]*>.*?</button>', re.S)
_BADGE = re.compile(r'<span class="sp-notif-badge"([^>]*)>([^<]*)</span>')
_LABEL = re.compile(r'aria-label="([^"]*)"\s+:aria-label="buttonLabel"')


@dataclass
class World:
    reader: User
    project: Project
    issues: list[Issue]
    wiki_slug: str


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    reader = AdminUserFactory.build(login="hnb_reader", status="active")
    project = ProjectFactory.build(key="HNB", identifier="hnb", name="Header bell", is_public=False)
    db.add_all([tracker, status, priority, reader, project])
    await db.flush()
    db.add_all([EnabledModule(project_id=project.id, name=m) for m in ("issue_tracking", "wiki")])
    issues = [
        IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=reader.id,
            subject=f"Bell task {n}",
        )
        for n in (1, 2)
    ]
    db.add_all(issues)
    await db.flush()
    page, _content = await WikiService().create_page(db, project.id, "Bell Page", "A page with a header.", reader)
    await db.commit()
    return World(reader, project, issues, page.slug)


async def _rows(db: AsyncSession, user: User, issue: Issue, n: int, *, read: bool = False, done: bool = False) -> None:
    at = utcnow() - timedelta(minutes=1)
    for i in range(n):
        # One unread row per group is allowed, so each row gets a group of its own.
        db.add(
            NotificationFactory.build(
                group_key=f"comment:issue:{issue.id}:{'read' if read or done else 'unread'}:{i}",
                user_id=user.id,
                project_id=issue.project_id,
                issue_id=issue.id,
                last_event_at=at,
                read_at=at if read or done else None,
                done_at=at if done else None,
            )
        )
    await db.commit()


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _bell(html: str) -> tuple[str, bool, str]:
    """The badge text, whether it is hidden, and the button's server-rendered accessible name."""
    bell = _BELL.search(html)
    assert bell, "no bell in the page"
    badge = _BADGE.search(bell.group(0))
    label = _LABEL.search(bell.group(0))
    assert badge and label
    return badge.group(2), " hidden" in badge.group(1), label.group(1)


async def test_the_badge_is_right_on_every_kind_of_page(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    other = world.issues[1]
    await _rows(db_session, world.reader, other, 3)
    await _rows(db_session, world.reader, other, 2, read=True)
    await _rows(db_session, world.reader, other, 1, done=True)

    for path in (
        "/",
        f"/projects/{world.project.key}/",
        f"/projects/{world.project.key}/issues/",
        f"/issue/{world.issues[0].display_key}/",
        f"/projects/{world.project.key}/wiki/{world.wiki_slug}/",
        "/my/preferences/",
    ):
        resp = await client.get(path, cookies=_cookies(world.reader))
        assert resp.status_code == 200, (path, resp.text[:500])
        assert _bell(resp.text) == ("3", False, "Notifications, 3 unread"), path


async def test_the_dashboard_says_the_count_without_loading_the_list(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await _rows(db_session, world.reader, world.issues[1], 1)

    resp = await client.get("/", cookies=_cookies(world.reader))

    assert resp.status_code == 200
    assert "1 unread notification" in resp.text
    # The old header list is gone: the popup loads its items when it opens.
    assert "sp-notif-item" not in resp.text


async def test_the_issue_page_leaves_out_the_rows_it_marks_read(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    opened, other = world.issues
    await _rows(db_session, world.reader, opened, 2)
    await _rows(db_session, world.reader, other, 1)

    resp = await client.get(f"/issue/{opened.display_key}/", cookies=_cookies(world.reader))

    assert resp.status_code == 200
    assert _bell(resp.text) == ("1", False, "Notifications, 1 unread")


async def test_zero_hides_the_badge_and_above_99_it_says_99_plus(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    resp = await client.get("/projects/", cookies=_cookies(world.reader))
    assert _bell(resp.text) == ("0", True, "Notifications")

    await _rows(db_session, world.reader, world.issues[1], 100)
    resp = await client.get("/projects/", cookies=_cookies(world.reader))
    assert _bell(resp.text) == ("99+", False, "Notifications, 99+ unread")
    assert 'data-unread-count="100"' in resp.text


async def test_the_bell_is_component_markup_without_inline_style_or_script(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await _rows(db_session, world.reader, world.issues[1], 1)
    resp = await client.get("/projects/", cookies=_cookies(world.reader))

    start = resp.text.index('<div class="dropdown sp-notif-bell"')
    end = resp.text.index('<span class="sp-visually-hidden" aria-live="polite"', start)
    bell = resp.text[start:end]
    assert 'x-data="notificationBell"' in bell
    assert "style=" not in bell and "<script" not in bell and "onclick" not in bell
    button = re.search(r"<button[^>]*sp-notif-bell-btn[^>]*>", bell)
    assert button
    for attr in ('type="button"', 'aria-haspopup="true"', 'aria-expanded="false"', 'aria-controls="sp-notif-popup"'):
        assert attr in button.group(0)
    assert 'id="sp-notif-popup"' in bell
    assert 'href="/my/notifications/"' in bell
    # The strings the component needs, rendered on the server.
    assert "%(num)s unread notifications" in bell
    assert 'data-announce="true"' in bell


async def test_switched_off_announcements_reach_the_component(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    world.reader.preferences = {"notifications": {"live_announcements": False}}
    await db_session.commit()

    resp = await client.get("/projects/", cookies=_cookies(world.reader))

    assert 'data-announce="false"' in resp.text


async def test_an_anonymous_visitor_gets_no_bell(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = AdminUserFactory.build(login="hnb_admin", status="active")
    db_session.add(admin)
    await db_session.flush()
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[])
    await db_session.commit()

    resp = await client.get("/projects/", follow_redirects=False)

    assert resp.status_code == 200
    assert "sp-notif-bell" not in resp.text
    assert "sp-notif-badge" not in resp.text


class _Session:
    """Records whether anything was asked of the database."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, *_args: object, **_kwargs: object) -> object:
        self.calls += 1
        raise AssertionError("no query expected")


@pytest.mark.parametrize(
    ("method", "headers"),
    [("POST", {}), ("GET", {"hx-request": "true"})],
    ids=["post", "htmx"],
)
async def test_only_a_full_page_load_counts(method: str, headers: dict[str, str]) -> None:
    request = SimpleNamespace(method=method, headers=headers, state=SimpleNamespace())
    session = _Session()

    await load_header_notifications(request, session, UserFactory.build(id=1))  # type: ignore[arg-type]

    assert session.calls == 0
    assert not hasattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY)


async def test_an_error_page_without_a_session_has_no_bell(client: AsyncClient) -> None:
    resp = await client.get("/no-such-page/", headers={"Accept": "text/html"})

    assert resp.status_code == 404
    assert "sp-notif-bell" not in resp.text
    assert 'x-data="notificationBell"' not in resp.text


async def test_an_error_page_for_a_signed_in_user_keeps_the_count(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await _rows(db_session, world.reader, world.issues[1], 2)

    resp = await client.get(
        f"/projects/{world.project.key}/wiki/no-such-page/",
        cookies=_cookies(world.reader),
        headers={"Accept": "text/html"},
    )

    assert resp.status_code == 404
    assert _bell(resp.text) == ("2", False, "Notifications, 2 unread")
