"""The project sidebar's Meetings entry is the same on every project page.

It used to show only on the overview and the meeting pages, the only pages
that worked out the rule; everywhere else it disappeared. Now the web layer
works it out once per full page load (``specivo.web.project_navigation``):

* a reader with ``view_meetings`` and the module on sees it on every project
  page (overview, issues, an issue, the board, the wiki, the calendar,
  settings, the meetings list);
* a reader without the permission, and everyone while the module is off,
  never sees it; an anonymous visitor of a public project never does either;
* working it out costs the page no query of its own.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.project import EnabledModule
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import Permission
from specivo.testing.sql_recorder import recorded_statements
from specivo.web import project_navigation as nav_module
from tests.factories.user import UserFactory
from tests.integration.meeting_world import World, _role, add_issue, build_world, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ITEM = 'data-testid="sidebar-project-meetings"'


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "PSN")
    await add_issue(db_session, w, "Sidebar")
    # Manages the project and views its wiki, but holds no meetings permission.
    role = await _role(db_session, "PSN Settings only", ["view_issues", "view_wiki", "manage_project"])
    settings_only = UserFactory.build(login="psn_settings_only", display_name="PSN settings only", status="active")
    db_session.add(settings_only)
    await db_session.flush()
    await join(db_session, settings_only, w.project, role)
    w.users["settings_only"] = settings_only
    await db_session.commit()
    return w


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _get(client: AsyncClient, world: World, who: str, url: str) -> Response:
    return await client.get(url, cookies=_cookies(world.user(who)), follow_redirects=False)


def _pages(world: World, *, settings: bool) -> list[str]:
    key = world.project.key
    issue = next(iter(world.issues.values()))
    pages = [
        f"/projects/{key}/",
        f"/projects/{key}/issues/",
        f"/projects/{key}/issues/?view=board",
        f"/issue/{issue.display_key}/",
        f"/projects/{key}/wiki/pages/",
        f"/projects/{key}/calendar/",
        f"/projects/{key}/roadmap/",
    ]
    return [*pages, f"/projects/{key}/settings/"] if settings else pages


def _more_pages(world: World, meeting_number: int) -> list[str]:
    """The rest of the project's pages a manager opens, the issue pages without the project in their path too."""
    key = world.project.key
    issue = next(iter(world.issues.values())).display_key
    return [
        f"/projects/{key}/backlog/",
        f"/projects/{key}/sprints/",
        f"/projects/{key}/time-entries/",
        f"/projects/{key}/timeline/",
        f"/projects/{key}/recurring-patterns/",
        f"/projects/{key}/agent-sessions/",
        f"/projects/{key}/ai-usage/",
        f"/projects/{key}/glossary/",
        f"/projects/{key}/decisions/",
        f"/projects/{key}/meetings/",
        f"/projects/{key}/meetings/{meeting_number}/",
        f"/projects/{key}/meeting-series/",
        f"/issue/{issue}/edit/",
        f"/issue/{issue}/agents/",
        f"/issue/{issue}/ai-usage/",
    ]


async def _walk(client: AsyncClient, world: World, who: str, urls: list[str]) -> dict[str, bool]:
    shown: dict[str, bool] = {}
    for url in urls:
        resp = await _get(client, world, who, url)
        assert resp.status_code == 200, (url, resp.status_code, resp.text[:300])
        assert 'data-testid="sidebar-project-calendar"' in resp.text, url  # the project's sidebar is there
        shown[url] = ITEM in resp.text
    return shown


async def test_a_reader_with_view_meetings_sees_the_entry_on_every_project_page(
    client: AsyncClient, world: World
) -> None:
    number = int((await create_meeting(client, world, "author"))["number"])
    # The Editor role views issues, the wiki and meetings.
    urls = [*_pages(world, settings=False), f"/projects/{world.project.key}/meetings/"]
    shown = await _walk(client, world, "author", urls)
    assert all(shown.values()), shown

    # The manager also opens the settings; an admin holds no membership at all.
    for who in ("manager", "admin"):
        shown = await _walk(client, world, who, [*_pages(world, settings=True), *_more_pages(world, number)])
        assert all(shown.values()), (who, shown)


async def test_the_entry_leads_to_the_projects_meetings(client: AsyncClient, world: World) -> None:
    resp = await _get(client, world, "author", f"/projects/{world.project.key}/issues/")
    assert f'href="/projects/{world.project.key}/meetings/" {ITEM}' in resp.text


async def test_a_reader_without_view_meetings_never_sees_it(client: AsyncClient, world: World) -> None:
    key = world.project.key
    issue = next(iter(world.issues.values()))
    issues_only = [f"/projects/{key}/", f"/projects/{key}/issues/", f"/issue/{issue.display_key}/"]
    assert not any((await _walk(client, world, "issues_only", issues_only)).values())
    shown = await _walk(client, world, "settings_only", _pages(world, settings=True))
    assert not any(shown.values()), shown


async def test_nobody_sees_it_while_the_module_is_off(
    db_session: AsyncSession, client: AsyncClient, world: World
) -> None:
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "meetings")
    )
    await db_session.commit()
    for who in ("manager", "admin", "author"):
        shown = await _walk(client, world, who, _pages(world, settings=who != "author"))
        assert not any(shown.values()), (who, shown)


async def test_the_entry_of_one_project_does_not_follow_the_reader_to_another(
    db_session: AsyncSession, client: AsyncClient, world: World
) -> None:
    # The reader may view meetings in the other project only: its pages show the entry, this one's do not.
    viewer = await _role(db_session, "PSN Other viewer", ["view_issues", "view_meetings"])
    issues_only = world.user("issues_only")
    await join(db_session, issues_only, world.other, viewer)
    await db_session.commit()
    other = await _get(client, world, "issues_only", f"/projects/{world.other.key}/issues/")
    assert other.status_code == 200
    assert ITEM in other.text
    here = await _get(client, world, "issues_only", f"/projects/{world.project.key}/issues/")
    assert ITEM not in here.text


async def test_an_anonymous_visitor_of_a_public_project_does_not_see_it(
    db_session: AsyncSession, client: AsyncClient, world: World
) -> None:
    admin = world.user("admin")
    world.project.is_public = True
    await set_anonymous_permissions(db_session, world.project, [Permission.VIEW_ISSUES], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[world.project.key])
    await db_session.commit()
    issue = next(iter(world.issues.values()))
    key = world.project.key
    for url in (f"/projects/{key}/", f"/projects/{key}/issues/", f"/issue/{issue.display_key}/"):
        resp = await client.get(url, follow_redirects=False)
        assert resp.status_code == 200, (url, resp.status_code)
        assert ITEM not in resp.text, url


async def test_htmx_requests_skip_the_work(client: AsyncClient, world: World, monkeypatch) -> None:
    calls: list[int] = []
    real = nav_module.project_navigation

    async def counting(session, user, project):
        calls.append(project.id)
        return await real(session, user, project)

    monkeypatch.setattr(nav_module, "project_navigation", counting)
    await client.get(
        f"/projects/{world.project.key}/issues/", cookies=_cookies(world.user("author")), headers={"HX-Request": "true"}
    )
    assert calls == []
    await _get(client, world, "author", f"/projects/{world.project.key}/issues/")
    assert calls == [world.project.id]


async def _statements(db: AsyncSession, client: AsyncClient, world: World, who: str, url: str) -> list[str]:
    await _get(client, world, who, url)  # warm the process-wide caches, as any earlier request would
    # Count twice and keep the shorter run: a short-lived cache may expire between the warm-up and the
    # counted request on a slow runner, while a query the navigation costs shows up in every run.
    best: list[str] | None = None
    for _ in range(2):
        with recorded_statements(db) as statements:
            resp = await _get(client, world, who, url)
        assert resp.status_code == 200, (url, resp.status_code)
        if best is None or len(statements) < len(best):
            best = list(statements)
    assert best is not None
    return best


def _readers(world: World) -> dict[str, list[str]]:
    """Who opens which pages: a manager, an admin (no membership), an Editor and a member without the permission."""
    key = world.project.key
    issue = next(iter(world.issues.values())).display_key
    return {
        "manager": _pages(world, settings=True),
        "admin": _pages(world, settings=True),
        "author": _pages(world, settings=False),
        "issues_only": [f"/projects/{key}/", f"/projects/{key}/issues/", f"/issue/{issue}/"],
    }


async def test_working_it_out_costs_the_page_no_query(
    db_session: AsyncSession, client: AsyncClient, world: World, monkeypatch
) -> None:
    readers = _readers(world)
    with_nav = {
        (who, url): await _statements(db_session, client, world, who, url)
        for who, urls in readers.items()
        for url in urls
    }

    async def nothing(*_args: object) -> None:
        return None

    monkeypatch.setattr(nav_module, "load_project_navigation_for_path", nothing)
    monkeypatch.setattr(nav_module, "load_project_navigation", nothing)
    # The issue pages import the loader by name; the path loader is looked up in its module at call time.
    from specivo.web.pages import ai_issue_usage, issue_agents, issues

    for module in (issues, issue_agents, ai_issue_usage):
        monkeypatch.setattr(module, "load_project_navigation", nothing)
    without = {
        (who, url): await _statements(db_session, client, world, who, url)
        for who, urls in readers.items()
        for url in urls
    }
    grew = {
        page: (len(with_nav[page]), len(without[page]))
        for page in with_nav
        if len(with_nav[page]) > len(without[page])  # fewer is fine: the page reuses what the navigation read
    }
    assert grew == {}, grew
