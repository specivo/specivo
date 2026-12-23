"""Int path ids beyond ``int4`` never reach the database: every route answers them without a 500.

``specivo.core.path_ids.bounded_path_ids`` runs on the API and web routers:
an ``int`` path parameter outside ``1`` .. ``MAX_DB_INT`` without a bound of
its own is the 404 of an unknown id; one with its own bound keeps its 422.

- The sweep: every API and web route with an ``int`` path parameter, every
  method, called as an administrator with ``99999999999`` in each int
  parameter and a real project and issue in the text ones, so the request
  gets as far as the id would. No answer is a 500 (nor an exception out of
  the app); a GET on a route without a bound of its own is a 404.
- The board lanes, the sprint board and its lanes answer an id beyond
  ``int4`` like an unknown status or sprint (404), and still serve a real one.
- The edges: ``MAX_DB_INT`` reaches the route (an unknown id there), ``0`` and
  negatives are the 404, text that is no integer stays FastAPI's 422.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from fastapi.routing import _IncludedRouter
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import BaseRoute

from specivo.core.constants import MAX_DB_INT
from specivo.core.path_ids import path_params, unbounded_int_path_params
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule, Project
from specivo.models.sprint import Sprint
from specivo.testing.conftest_base import _test_app
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

KEY = "IPB"
BEYOND = "99999999999"
_PARAM = re.compile(r"{([^}:]+)(?::[^}]+)?}")


@dataclass
class World:
    project: Project
    issue: Issue
    status_id: int
    sprint_id: int


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, admin_client: AsyncClient) -> World:
    status = StatusFactory.build(name=f"{KEY} New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name=f"{KEY} Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{KEY} Normal", position=1)
    project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="Path id bounds")
    db_session.add_all([tracker, priority, project])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    sprint = Sprint(project_id=project.id, name="Sprint 1", status="active")
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=KEY,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=admin_client.state.user.id,
        subject="Bounded ids",
    )
    db_session.add_all([sprint, issue])
    await db_session.commit()
    return World(project, issue, status.id, sprint.id)


def _routes(routes: list[BaseRoute]) -> Iterator[BaseRoute]:
    for route in routes:
        if isinstance(route, _IncludedRouter):
            yield from _routes(route.effective_candidates())  # type: ignore[arg-type]
        else:
            yield route


def _int_params(route: Any) -> set[str]:
    return {p.alias for p in path_params(route.dependant) if p.field_info.annotation is int}


def _swept() -> list[tuple[Any, set[str]]]:
    """Every API and web route with an int path parameter (not the sitemaps: their chunks count from 0)."""
    found = []
    for route in _routes(_test_app.routes):
        if getattr(route, "dependant", None) is None or "/sitemaps/" in route.path:
            continue
        ints = _int_params(route)
        if ints:
            found.append((route, ints))
    return found


def _url(path: str, ints: set[str], w: World) -> str:
    def value(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in ints:
            return BEYOND
        if name == "issue_ref":
            return w.issue.display_key
        if name in ("key", "project_key", "project", "identifier"):
            return KEY
        return "sweep"

    return _PARAM.sub(value, path)


async def test_no_route_answers_an_id_beyond_int4_with_a_500(admin_client: AsyncClient, world: World) -> None:
    swept = _swept()
    assert len(swept) > 300, "route walk found too few routes; has FastAPI's router layout changed?"
    cookies = {"access_token": admin_client.state.token}
    failures: list[str] = []
    for route, ints in swept:
        url = _url(route.path, ints, world)
        own_bound = not set(unbounded_int_path_params(route)) & ints
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            try:
                resp = await admin_client.request(method, url, cookies=cookies, follow_redirects=False)
            except Exception as exc:  # an exception out of the app is the 500 being looked for
                failures.append(f"{method} {url}: {type(exc).__name__}: {exc}"[:300])
                continue
            if resp.status_code >= 500:
                failures.append(f"{method} {url}: {resp.status_code}")
            elif method == "GET" and not own_bound and resp.status_code != 404:
                failures.append(f"{method} {url}: {resp.status_code}, expected the unknown id's 404")
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    "path",
    [
        "/partials/projects/{key}/issues/board/lanes/{beyond}/",
        "/partials/projects/{key}/sprints/{beyond}/board/",
        "/partials/projects/{key}/sprints/{sprint}/board/lanes/{beyond}/",
        "/partials/projects/{key}/sprints/{beyond}/board/lanes/{status}/",
        "/projects/{key}/sprints/{beyond}/board/",
    ],
)
async def test_board_lanes_answer_an_id_beyond_int4_like_an_unknown_one(
    admin_client: AsyncClient, world: World, path: str
) -> None:
    fill = {"key": KEY, "sprint": world.sprint_id, "status": world.status_id}
    beyond = await admin_client.get(path.format(beyond=BEYOND, **fill))
    unknown = await admin_client.get(path.format(beyond=MAX_DB_INT, **fill))
    assert beyond.status_code == unknown.status_code == 404


async def test_a_real_lane_is_still_served(admin_client: AsyncClient, world: World) -> None:
    resp = await admin_client.get(f"/partials/projects/{KEY}/issues/board/lanes/{world.status_id}/")
    assert resp.status_code == 200, resp.text
    resp = await admin_client.get(f"/partials/projects/{KEY}/sprints/{world.sprint_id}/board/lanes/{world.status_id}/")
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    ("value", "status"),
    [("0", 404), ("-1", 404), ("-99999999999", 404), (str(MAX_DB_INT + 1), 404), ("abc", 422), ("1.5", 422)],
)
async def test_the_edges_of_the_range(admin_client: AsyncClient, world: World, value: str, status: int) -> None:
    resp = await admin_client.get(f"/api/v1/projects/{KEY}/sprints/{value}/")
    assert resp.status_code == status, resp.text


async def test_the_largest_id_reaches_the_route(admin_client: AsyncClient, world: World) -> None:
    resp = await admin_client.get(f"/api/v1/projects/{KEY}/sprints/{MAX_DB_INT}/")
    assert resp.status_code == 404
    real = await admin_client.get(f"/api/v1/projects/{KEY}/sprints/{world.sprint_id}/")
    assert real.status_code == 200, real.text


async def test_a_route_with_its_own_bound_keeps_its_422(admin_client: AsyncClient, world: World) -> None:
    resp = await admin_client.get(f"/api/v1/projects/{KEY}/meeting-series/{BEYOND}/")
    bounded = [r for r, _ in _swept() if r.path.endswith("/meeting-series/{series_id}/") and "GET" in r.methods]
    assert bounded and not unbounded_int_path_params(bounded[0])
    assert resp.status_code == 422, resp.text
