"""Web pages page their lists with ``page`` (1-based) and ``per_page``, never ``offset``/``limit``.

- No web route declares an ``offset`` or ``limit`` query parameter; the REST
  API and MCP keep theirs, and so do the JSON suggestion endpoints of the
  search-as-you-type fields, which speak the same protocol as the API's.
- The shared dependency refuses out-of-range values, and a page past the end
  renders the empty state with a link back to the last page.
- Pager links keep the filters and leave defaults out.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from fastapi.dependencies.models import Dependant
from fastapi.routing import _IncludedRouter
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import BaseRoute

from specivo.models.project import EnabledModule, Project
from specivo.testing.conftest_base import _test_app
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

pytestmark = pytest.mark.integration

KEY = "WPGP"

#: Web routes allowed to keep offset/limit: the JSON suggestion endpoints behind
#: ``filterCombobox``, which also talks to the REST API's search endpoints and so
#: sends the API's parameters. They are fetched by script, never shown in the address bar.
SUGGESTION_ENDPOINTS = frozenset(
    {
        "/time-entries/projects/",
        "/time-entries/people/",
        "/time-entries/issues/",
        "/my/ai-usage/issues/",
        "/projects/{project_key}/agent-sessions/{session_id}/issues/search/",
        "/admin/audit-log/event-types/",
        "/admin/conversations/sources/projects/",
        "/admin/conversations/sources/accounts/",
        "/admin/conversations/erasure/people/",
        "/clients/_projects/",
        "/projects/{project_key}/meetings/{number}/speakers/people/",
        "/projects/{project_key}/conversations/chat/{number}/people/choices/",
        "/projects/{project_key}/conversations/chat/{number}/members/choices/",
        "/projects/{project_key}/conversations/clients/",
        "/projects/{project_key}/conversation-requests/chats/",
        "/projects/{project_key}/conversation-requests/{request_id}/assignees/",
        "/projects/{project_key}/meeting-series/topics/",
        "/projects/{project_key}/meeting-form/versions/",
        "/projects/{project_key}/meeting-form/sprints/",
        "/partials/links/targets/",
    }
)


def _routes(routes: list[BaseRoute]) -> Iterator[object]:
    for route in routes:
        if isinstance(route, _IncludedRouter):
            yield from _routes(route.effective_candidates())  # type: ignore[arg-type]
        else:
            yield route


def _query_names(dependant: Dependant) -> set[str]:
    names = {p.alias for p in dependant.query_params}
    for sub in dependant.dependencies:
        names |= _query_names(sub)
    return names


def _paging_like(name: str) -> bool:
    return name in ("offset", "limit") or name.endswith(("_offset", "_limit"))


def test_no_web_route_takes_offset_or_limit() -> None:
    offenders: list[str] = []
    checked = 0
    for route in _routes(_test_app.routes):
        path = getattr(route, "path", "")
        dependant = getattr(route, "dependant", None)
        if dependant is None or path.startswith(("/api/", "/mcp")):
            continue
        checked += 1
        names = sorted(n for n in _query_names(dependant) if _paging_like(n))
        if names and path not in SUGGESTION_ENDPOINTS:
            offenders.append(f"{path}: {', '.join(names)}")
    assert checked > 100, "route walk found too few web routes; has FastAPI's router layout changed?"
    assert not offenders, "Web routes page with page/per_page (specivo.web.pagination):\n" + "\n".join(offenders)


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, admin_client: AsyncClient) -> Project:
    status = StatusFactory.build(name=f"{KEY} New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name=f"{KEY} Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{KEY} Normal", position=1)
    project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="Page param")
    db_session.add_all([tracker, priority, project])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    db_session.add_all(
        IssueFactory.build(
            project_id=project.id,
            project_key=KEY,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=admin_client.state.user.id,
            subject=f"Paged {n:02d}",
        )
        for n in range(1, 31)
    )
    await db_session.commit()
    return project


def _url(query: str = "") -> str:
    return f"/projects/{KEY}/issues/" + (f"?{query}" if query else "")


def _pager_links(html: str) -> list[dict[str, list[str]]]:
    hrefs = re.findall(r'<a href="([^"]*)" class="sp-page-link"', html)
    return [parse_qs(urlsplit(unescape(h)).query) for h in hrefs]


@pytest.mark.parametrize("query", ["page=0", "page=-1", "page=abc", "per_page=0", "per_page=101", "page=100001"])
async def test_out_of_range_values_are_refused(admin_client: AsyncClient, project: Project, query: str) -> None:
    resp = await admin_client.get(_url(f"view=list&{query}"))
    assert resp.status_code == 422


async def test_issue_list_pages_and_keeps_the_filters(admin_client: AsyncClient, project: Project) -> None:
    resp = await admin_client.get(_url("view=list&status=all&sort=subject:asc&page=2&per_page=10"))
    assert resp.status_code == 200
    html = resp.text
    assert "11–20 of 30" in html and "Page 2 of 3" in html
    assert "Paged 11" in html and "Paged 10" not in html and "Paged 21" not in html
    assert 'aria-current="page">2<' in html
    links = _pager_links(html)
    assert links, "no pager links"
    for query in links:
        assert query["status"] == ["all"] and query["sort"] == ["subject:asc"] and query["view"] == ["list"]
        assert query["per_page"] == ["10"]
        assert "offset" not in query and "limit" not in query
    # Page 1 is written without a page number.
    assert {"status": ["all"], "sort": ["subject:asc"], "view": ["list"], "per_page": ["10"]} in links
    # The size select starts over at page one with the same filters.
    base = unescape(re.search(r'data-pagination-per-page data-base-url="([^"]*)"', html).group(1))
    assert parse_qs(urlsplit(base).query) == {"status": ["all"], "sort": ["subject:asc"], "view": ["list"]}


async def test_default_page_size_leaves_per_page_out(admin_client: AsyncClient, project: Project) -> None:
    html = (await admin_client.get(_url("view=list&status=all"))).text
    assert "1–25 of 30" in html
    assert all("per_page" not in q for q in _pager_links(html))
    assert {"status": ["all"], "view": ["list"], "page": ["2"]} in _pager_links(html)


async def test_a_page_past_the_end_links_back_to_the_last_page(admin_client: AsyncClient, project: Project) -> None:
    resp = await admin_client.get(_url("view=list&status=all&page=7"))
    assert resp.status_code == 200
    html = resp.text
    assert 'data-testid="pagination-past-end"' in html
    assert "No issues found" not in html
    link = re.search(r'data-testid="pagination-past-end".*?<a href="([^"]*)"', html, re.S).group(1)
    assert parse_qs(urlsplit(unescape(link)).query) == {"status": ["all"], "view": ["list"], "page": ["2"]}


async def test_issue_table_partial_takes_the_page(admin_client: AsyncClient, project: Project) -> None:
    resp = await admin_client.get(
        "/partials/issues/table/",
        params={"project_key": KEY, "status": "all", "sort": "subject:asc", "page": 3, "per_page": 10},
    )
    assert resp.status_code == 200
    assert "Paged 21" in resp.text and "Paged 20" not in resp.text


async def test_time_entry_list_takes_the_page(admin_client: AsyncClient, project: Project) -> None:
    resp = await admin_client.get("/time-entries/", params={"page": 4, "per_page": 50})
    assert resp.status_code == 200
    assert (await admin_client.get("/time-entries/", params={"page": 0})).status_code == 422


async def test_backlog_takes_the_page(admin_client: AsyncClient, project: Project) -> None:
    resp = await admin_client.get(f"/projects/{KEY}/backlog/", params={"page": 2})
    assert resp.status_code == 200
    assert "26–30 of 30" in resp.text


async def test_issue_list_total_past_the_count_cap_reads_n_plus(
    admin_client: AsyncClient, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.core import constants

    monkeypatch.setattr(constants, "ISSUE_LIST_COUNT_CAP", 20)
    html = (await admin_client.get(_url("view=list&status=all&per_page=10"))).text
    # The count stops one past the cap: "20+", and the pager reaches the page after the cap.
    assert "1–10 of 20+" in html
    assert "Page 1 of 3" in html
    # A page past the cap counts on to one past its end, so the next page is still offered.
    html = (await admin_client.get(_url("view=list&status=all&per_page=10&page=3"))).text
    assert "21–30 of 30" in html
