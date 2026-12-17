"""``specivo_list_issues`` on a long list: the cursor line, the capped total and the bounded hour sums.

- When more issues follow, the answer ends with ``Next page: cursor=...``;
  passing it back returns the next issues, and the last page has no such line.
- The header's total stops at ``ISSUE_LIST_COUNT_CAP`` (``N+ total``).
- The hours line sums every matching issue up to ``ISSUE_LIST_SUM_CAP``
  issues; past that it says the listing is not summed.
  The issues shown keep their own hours, spent hours included.
- An offset past ``ISSUE_LIST_MAX_OFFSET``, or with a cursor, is an error
  that points to the cursor.
- metadata_filters is bounded: at most 20 filters, each at most 512 characters.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.core.exceptions import ValidationError
from specivo.mcp.tools import _list_issues, estimates
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule, Project
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_CURSOR = re.compile(r"^Next page: cursor=(\S+)$", re.MULTILINE)
_KEY = re.compile(r"^  (MLP-\d+)  ", re.MULTILINE)


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    db = db_session
    status = StatusFactory.build(name="Mlp Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Mlp Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Mlp Normal")
    admin = AdminUserFactory.build(login="mlp_admin", status="active")
    project = ProjectFactory.build(key="MLP", identifier="mlp")
    db.add_all([tracker, priority, admin, project])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    db.add_all(
        IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            subject=f"Mlp {n}",
            status_id=status.id,
            tracker_id=tracker.id,
            priority_id=priority.id,
            author_id=admin.id,
            estimated_hours=Decimal(n),
        )
        for n in range(1, 8)
    )
    await db.commit()
    return admin


async def test_the_cursor_line_leads_to_the_next_page(db_session: AsyncSession, admin: User) -> None:
    keys: list[str] = []
    cursor: str | None = None
    for _round in range(10):
        text = await _list_issues(db_session, admin, "MLP", status="all", sort="id:asc", limit=3, cursor=cursor)
        keys.extend(_KEY.findall(text))
        found = _CURSOR.search(text)
        if found is None:
            break
        cursor = found.group(1)
    assert keys == [f"MLP-{n}" for n in range(1, 8)]


async def test_the_total_and_the_sums_are_bounded(
    db_session: AsyncSession, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = await _list_issues(db_session, admin, "MLP", status="all", limit=2)
    assert "Issues for MLP (7 total" in text
    assert "Hours (7 issues): estimated 28h" in text

    monkeypatch.setattr(constants, "ISSUE_LIST_COUNT_CAP", 5)
    monkeypatch.setattr(estimates, "ISSUE_LIST_SUM_CAP", 6)
    text = await _list_issues(db_session, admin, "MLP", status="all", limit=2)
    assert "Issues for MLP (5+ total" in text
    assert "Hours: not summed, more than 6 issues match" in text
    assert "[hours: est" in text  # the issues shown still carry their own hours

    monkeypatch.setattr(estimates, "ISSUE_LIST_SUM_CAP", 7)
    text = await _list_issues(db_session, admin, "MLP", status="all", limit=2)
    assert "Hours (7 issues): estimated 28h" in text


async def test_issues_keep_their_spent_hours_past_the_sum_cap(
    db_session: AsyncSession, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_session
    project = (await db.execute(select(Project).where(Project.key == "MLP"))).scalar_one()
    first = (
        await db.execute(select(Issue).where(Issue.project_id == project.id, Issue.sequence_number == 1))
    ).scalar_one()
    activity = TimeEntryActivityFactory.build(name="Mlp Development", is_default=True)
    db.add(activity)
    await db.flush()
    db.add(
        TimeEntry(
            project_id=project.id,
            issue_id=first.id,
            user_id=admin.id,
            activity_id=activity.id,
            hours=Decimal("1.5"),
            spent_on=date(2026, 12, 1),
            source="manual",
        )
    )
    await db.commit()

    text = await _list_issues(db, admin, "MLP", status="all", sort="id:asc", limit=2)
    assert "spent 1.5h" in text.split("Hours (7 issues)")[1]

    monkeypatch.setattr(estimates, "ISSUE_LIST_SUM_CAP", 6)
    text = await _list_issues(db, admin, "MLP", status="all", sort="id:asc", limit=2)
    assert "Hours: not summed" in text
    line = next(line for line in text.splitlines() if "MLP-1 " in line)
    assert "spent 1.5h" in line, text


@pytest.mark.parametrize(("offset", "cursor"), [(constants.ISSUE_LIST_MAX_OFFSET + 1, None), (2, "anything")])
async def test_bad_paging_is_an_error(db_session: AsyncSession, admin: User, offset: int, cursor: str | None) -> None:
    with pytest.raises(ValidationError) as caught:
        await _list_issues(db_session, admin, "MLP", status="all", offset=offset, cursor=cursor)
    if offset > constants.ISSUE_LIST_MAX_OFFSET:
        assert "Next page: cursor=" in caught.value.message


@pytest.mark.parametrize(
    ("filters", "message"),
    [
        ([f"k{n}=v" for n in range(21)], "at most 20 metadata filters"),
        (["component=" + "x" * 503], "at most 512 characters"),
    ],
)
async def test_metadata_filters_are_bounded(
    db_session: AsyncSession, admin: User, filters: list[str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await _list_issues(db_session, admin, "MLP", status="all", metadata_filters=filters)
    # At the limits the call goes through.
    text = await _list_issues(
        db_session, admin, "MLP", status="all", metadata_filters=[f"k{n}=v" for n in range(19)] + ["c=" + "x" * 510]
    )
    assert "Issues for MLP" in text
