"""``GET /api/v1/projects/{key}/issues/``: cursor paging, the bounded offset and the capped count.

Following ``next_cursor`` reads every issue once, in the list's order, with
the filters and sort of the first request; the last page has no cursor. An
offset past ``ISSUE_LIST_MAX_OFFSET``, an offset with a cursor and a cursor
made for another sort are 422s. Past ``ISSUE_LIST_COUNT_CAP`` the total is a
lower bound.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.models.project import EnabledModule, Project
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_URL = "/api/v1/projects/CAPI/issues/"


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    db = db_session
    status = StatusFactory.build(name="Capi Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Capi Task", default_status_id=status.id)
    priorities = [PriorityFactory.build(name=f"Capi P{n}") for n in (1, 2, 3)]
    author = UserFactory.build(login="capi_author", status="active")
    found = ProjectFactory.build(key="CAPI", identifier="capi")
    db.add_all([tracker, *priorities, author, found])
    await db.flush()
    db.add(EnabledModule(project_id=found.id, name="issue_tracking"))
    db.add_all(
        IssueFactory.build(
            project_id=found.id,
            project_key=found.key,
            sequence_number=n,
            subject=f"Capi {n % 4}",
            status_id=status.id,
            tracker_id=tracker.id,
            priority_id=priorities[n % 3].id,
            author_id=author.id,
            issue_metadata={"component": "api" if n % 2 else "web"},
        )
        for n in range(1, 24)
    )
    await db.commit()
    return found


async def _pages(client: AsyncClient, **params: object) -> list[list[str]]:
    pages: list[list[str]] = []
    query: dict[str, object] = {"status": "all", "limit": 5, **params}
    for _round in range(20):
        resp = await client.get(_URL, params=query)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        pages.append([item["key"] for item in body["items"]])
        if body["next_cursor"] is None:
            return pages
        query = {**query, "cursor": body["next_cursor"]}
    raise AssertionError("paging did not end")


@pytest.mark.parametrize("sort", ["created_at:desc", "subject:asc,priority_id:desc", "id:desc"])
async def test_next_cursor_reads_every_issue_once_in_order(
    admin_client: AsyncClient, project: Project, sort: str
) -> None:
    whole = await admin_client.get(_URL, params={"status": "all", "limit": 200, "sort": sort})
    expected = [item["key"] for item in whole.json()["items"]]
    assert len(expected) == 23
    pages = await _pages(admin_client, sort=sort)
    assert [len(page) for page in pages] == [5, 5, 5, 5, 3]
    assert [key for page in pages for key in page] == expected


async def test_offset_still_works_up_to_the_limit_and_gives_a_cursor(
    admin_client: AsyncClient, project: Project
) -> None:
    first = (await admin_client.get(_URL, params={"status": "all", "limit": 5})).json()
    second = (await admin_client.get(_URL, params={"status": "all", "limit": 5, "offset": 5})).json()
    by_cursor = (
        await admin_client.get(_URL, params={"status": "all", "limit": 5, "cursor": first["next_cursor"]})
    ).json()
    assert [i["key"] for i in second["items"]] == [i["key"] for i in by_cursor["items"]]
    assert second["next_cursor"] == by_cursor["next_cursor"]
    assert (first["total_count"], first["total_is_lower_bound"]) == (23, False)


async def test_filters_apply_to_every_page(admin_client: AsyncClient, project: Project) -> None:
    pages = await _pages(admin_client, subject_contains="Capi 1")
    assert sum(len(page) for page in pages) == 6


@pytest.mark.parametrize(
    "params",
    [
        {"offset": constants.ISSUE_LIST_MAX_OFFSET + 1},
        {"offset": 5, "cursor": "x"},
        {"cursor": "not-a-cursor"},
    ],
)
async def test_bad_paging_is_a_422(admin_client: AsyncClient, project: Project, params: dict) -> None:
    resp = await admin_client.get(_URL, params={"status": "all", **params})
    assert resp.status_code == 422, resp.text


async def test_a_cursor_with_another_sort_is_a_422(admin_client: AsyncClient, project: Project) -> None:
    first = (await admin_client.get(_URL, params={"status": "all", "limit": 5})).json()
    resp = await admin_client.get(_URL, params={"status": "all", "sort": "subject:asc", "cursor": first["next_cursor"]})
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["field"] == "cursor"


async def test_the_total_is_a_lower_bound_past_the_cap(
    admin_client: AsyncClient, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "ISSUE_LIST_COUNT_CAP", 10)
    body = (await admin_client.get(_URL, params={"status": "all", "limit": 5})).json()
    assert (body["total_count"], body["total_is_lower_bound"]) == (11, True)
    body = (await admin_client.get(_URL, params={"status": "all", "limit": 5, "subject_contains": "Capi 1"})).json()
    assert (body["total_count"], body["total_is_lower_bound"]) == (6, False)
