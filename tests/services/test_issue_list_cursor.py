"""Keyset paging and the capped count of ``IssueService.list_issues``.

Forty issues with ties and NULLs in every sortable column. Under each sort
the list supports, following ``next_cursor`` page by page returns the same
issues, in the same order, as one unpaged read: each exactly once. Issues
inserted while paging (in front of, inside and after the part already read)
never make an earlier issue come again or go missing. The count stops one
past its cap and says so.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.core.exceptions import ValidationError
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.issue_service import IssueService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import ClosedStatusFactory, PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = IssueService()
_ALL = {"status": "all"}
_START = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)

SORTS = [
    "created_at:desc",
    "created_at:asc",
    "updated_at:desc",
    "subject:asc",
    "subject:desc",
    "priority_id:desc,updated_at:desc",
    "status_id:asc,created_at:desc",
    "tracker_id:desc",
    "assigned_to_id:asc",
    "assigned_to_id:desc",
    "due_date:asc",
    "due_date:desc,subject:asc",
    "done_ratio:desc",
    "id:desc",
    "id:asc",
]


@dataclass
class World:
    project: Project
    admin: User
    values: dict[str, Any]
    next_number: int = 41

    def issue(self, n: int, **overrides: Any) -> Issue:
        v = self.values
        fields: dict[str, Any] = {
            "status_id": v["statuses"][n % 2],
            "tracker_id": v["trackers"][n % 3 % 2],
            "priority_id": v["priorities"][n % 3 % 2],
            "author_id": self.admin.id,
            "assigned_to_id": None if n % 3 == 0 else v["people"][n % 2],
            # Every fourth pair shares a creation time: ties broken by the id.
            "created_at": _START + timedelta(hours=n // 2),
            "updated_at": _START + timedelta(days=n % 5),
            "due_date": None if n % 4 == 0 else date(2026, 6, 1) + timedelta(days=n % 3),
            "done_ratio": (n % 3) * 50,
            "subject": f"Cursor {'same' if n % 6 == 0 else n:>04}",
            **overrides,
        }
        return IssueFactory.build(project_id=self.project.id, project_key=self.project.key, sequence_number=n, **fields)


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    open_status = StatusFactory.build(name="Cur Open")
    closed = ClosedStatusFactory.build(name="Cur Closed")
    db.add_all([open_status, closed])
    await db.flush()
    trackers = [TrackerFactory.build(name=f"Cur T{n}", default_status_id=open_status.id) for n in (1, 2)]
    priorities = [PriorityFactory.build(name=f"Cur P{n}") for n in (1, 2)]
    project = ProjectFactory.build(key="CUR", identifier="cur")
    admin = AdminUserFactory.build(login="cur_admin", status="active")
    people = [UserFactory.build(login=f"cur_dev{n}", status="active") for n in (1, 2)]
    db.add_all([*trackers, *priorities, project, admin, *people])
    await db.flush()
    world = World(
        project=project,
        admin=admin,
        values={
            "statuses": [open_status.id, closed.id],
            "trackers": [t.id for t in trackers],
            "priorities": [p.id for p in priorities],
            "people": [p.id for p in people],
        },
    )
    db.add_all(world.issue(n) for n in range(1, 41))
    await db.commit()
    return world


async def _all_ids(db: AsyncSession, w: World, sort: str) -> list[int]:
    page = await _svc.list_issues(db, w.project.id, _ALL, sort, 0, 200, w.admin)
    assert page.next_cursor is None
    return [i.id for i in page.items]


async def _paged_ids(db: AsyncSession, w: World, sort: str, limit: int, between: Any = None) -> list[int]:
    seen: list[int] = []
    cursor: str | None = None
    for _round in range(100):
        page = await _svc.list_issues(db, w.project.id, _ALL, sort, 0, limit, w.admin, cursor=cursor)
        seen.extend(i.id for i in page.items)
        if page.next_cursor is None:
            return seen
        assert len(page.items) == limit
        cursor = page.next_cursor
        if between is not None:
            await between(len(seen))
    raise AssertionError("paging did not end")


@pytest.mark.parametrize("sort", SORTS)
async def test_cursor_pages_return_every_issue_once_in_order(db_session: AsyncSession, w: World, sort: str) -> None:
    expected = await _all_ids(db_session, w, sort)
    assert len(expected) == 40
    for limit in (1, 7, 40):
        assert await _paged_ids(db_session, w, sort, limit) == expected, (sort, limit)


@pytest.mark.parametrize("sort", SORTS)
async def test_issues_added_while_paging_do_not_repeat_or_hide_others(
    db_session: AsyncSession, w: World, sort: str
) -> None:
    before = await _all_ids(db_session, w, sort)

    async def insert(_read: int) -> None:
        # A copy of an early, a middle and a late issue's sort values: new rows
        # land before, among and after what was read.
        for template in (2, 21, 39):
            n = w.next_number
            w.next_number += 1
            source = w.issue(template)
            copy = w.issue(
                n,
                created_at=source.created_at,
                updated_at=source.updated_at,
                due_date=source.due_date,
                assigned_to_id=source.assigned_to_id,
                done_ratio=source.done_ratio,
                subject=source.subject,
                status_id=source.status_id,
                tracker_id=source.tracker_id,
                priority_id=source.priority_id,
            )
            db_session.add(copy)
        await db_session.commit()

    seen = await _paged_ids(db_session, w, sort, 6, between=insert)
    assert len(seen) == len(set(seen)), "an issue came twice"
    assert set(before) <= set(seen), "an issue went missing"
    # The original issues keep their relative order.
    assert [i for i in seen if i in set(before)] == before


async def test_a_cursor_from_another_sort_or_a_made_up_one_is_refused(db_session: AsyncSession, w: World) -> None:
    page = await _svc.list_issues(db_session, w.project.id, _ALL, "created_at:desc", 0, 5, w.admin)
    assert page.next_cursor
    with pytest.raises(ValidationError):
        await _svc.list_issues(db_session, w.project.id, _ALL, "subject:asc", 0, 5, w.admin, cursor=page.next_cursor)
    with pytest.raises(ValidationError):
        await _svc.list_issues(db_session, w.project.id, _ALL, "created_at:desc", 0, 5, w.admin, cursor="bogus")


async def test_the_count_stops_one_past_its_cap(
    db_session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "ISSUE_LIST_COUNT_CAP", 10)
    page = await _svc.list_issues(db_session, w.project.id, _ALL, "", 0, 5, w.admin)
    assert (page.total, page.total_is_lower_bound, page.total_label) == (11, True, "10+")
    # A page past the cap counts on to one past its end, so the next page is offered.
    page = await _svc.list_issues(db_session, w.project.id, _ALL, "", 20, 5, w.admin)
    assert (page.total, page.total_is_lower_bound) == (26, True)
    # The last page counts every issue: an exact total.
    page = await _svc.list_issues(db_session, w.project.id, _ALL, "", 35, 5, w.admin)
    assert (page.total, page.total_is_lower_bound, page.next_cursor) == (40, False, None)
    # Under the cap the count is exact.
    narrow = {**_ALL, "subject_contains": "same"}
    page = await _svc.list_issues(db_session, w.project.id, narrow, "", 0, 5, w.admin)
    assert page.total_is_lower_bound is False
    assert page.total == len(await _all_narrow(db_session, w, narrow)) == 6


async def _all_narrow(db: AsyncSession, w: World, filters: dict) -> list[Issue]:
    return (await _svc.list_issues(db, w.project.id, filters, "", 0, 200, w.admin)).items
