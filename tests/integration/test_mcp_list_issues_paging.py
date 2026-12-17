"""``specivo_list_issues`` on a long list: the cursor line, the capped total and the bounded hour sums.

- When more issues follow, the answer ends with ``Next page: cursor=...``;
  passing it back returns the next issues, and the last page has no such line.
- The header's total stops at ``ISSUE_LIST_COUNT_CAP`` (``N+ total``).
- The hours line sums every matching issue up to ``ISSUE_LIST_SUM_CAP``
  issues; past that it says the listing is not summed.
- An offset past ``ISSUE_LIST_MAX_OFFSET``, or with a cursor, is an error.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.core.exceptions import ValidationError
from specivo.mcp.tools import _list_issues, estimates
from specivo.models.project import EnabledModule
from specivo.models.user import User
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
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


@pytest.mark.parametrize(("offset", "cursor"), [(constants.ISSUE_LIST_MAX_OFFSET + 1, None), (2, "anything")])
async def test_bad_paging_is_an_error(db_session: AsyncSession, admin: User, offset: int, cursor: str | None) -> None:
    with pytest.raises(ValidationError):
        await _list_issues(db_session, admin, "MLP", status="all", offset=offset, cursor=cursor)
