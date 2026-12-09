"""Service tests for ``RecurringPatternService.upcoming_occurrences``.

The REST, MCP and web previews all delegate to this method, so it carries the
preview rules: skip exceptions act as EXDATEs, the window is capped at the
server's maximum lead time, and already generated occurrences can be left out.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.recurring_pattern import RecurringPatternCreate
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = pytest.mark.service

# A Wednesday: the first weekly-on-Monday occurrence after it is on 2026-03-09.
_START = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)

_service = RecurringPatternService()


def _mondays(first: datetime, count: int) -> list[datetime]:
    return [first + timedelta(days=7 * k) for k in range(count)]


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    proj = ProjectFactory.build(key="RUPC", identifier="rec-upcoming")
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)
    return proj


@pytest_asyncio.fixture
async def status_open(db_session: AsyncSession) -> IssueStatus:
    s = StatusFactory.build(name="New", position=1, category="backlog")
    db_session.add(s)
    await db_session.commit()
    await db_session.refresh(s)
    return s


@pytest_asyncio.fixture
async def tracker(db_session: AsyncSession, status_open: IssueStatus) -> Tracker:
    t = TrackerFactory.build(name="Task", default_status_id=status_open.id)
    db_session.add(t)
    await db_session.commit()
    await db_session.refresh(t)
    return t


@pytest_asyncio.fixture
async def priority(db_session: AsyncSession) -> IssuePriority:
    p = PriorityFactory.build(name="Normal", is_default=True, position=2)
    db_session.add(p)
    await db_session.commit()
    await db_session.refresh(p)
    return p


@pytest_asyncio.fixture
async def author(db_session: AsyncSession, project: Project) -> User:
    """The patterns' author: generation needs them to add issues in the project."""
    user = UserFactory.build(login="rupc_author", status="active")
    db_session.add(user)
    await db_session.flush()
    role = Role(name="rupc_author role", permissions=["view_issues", "add_issues"], builtin=0)
    member = Member(project_id=project.id, user_id=user.id)
    db_session.add_all([role, member])
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def make_weekly(
    db_session: AsyncSession,
    project: Project,
    tracker: Tracker,
    status_open: IssueStatus,
    priority: IssuePriority,
    author: User,
):
    """Factory for a weekly-on-Monday pattern at 09:00 local time."""

    async def _make(timezone: str = "UTC", **overrides) -> RecurringPattern:
        data = {
            "name": "Weekly review",
            "template_tracker_id": tracker.id,
            "template_status_id": status_open.id,
            "template_priority_id": priority.id,
            "template_subject": "Weekly review",
            "freq": "weekly",
            "rrule_interval": 1,
            "byday": ["MO"],
            "dtstart": datetime(2026, 1, 5, 9, 0, tzinfo=ZoneInfo(timezone)),
            "timezone": timezone,
            "creation_lead_time_days": 30,
        }
        data.update(overrides)
        pattern = await _service.create(db_session, project, RecurringPatternCreate(**data), author)
        await db_session.commit()
        return pattern

    return _make


@pytest.mark.parametrize(
    ("timezone", "utc_hour"),
    [("UTC", 9), ("Asia/Bangkok", 2)],
)
async def test_weekly_pattern_in_window(db_session: AsyncSession, make_weekly, timezone: str, utc_hour: int) -> None:
    """Local 09:00 every Monday comes back as UTC instants inside the window."""
    pattern = await make_weekly(timezone)

    result = await _service.upcoming_occurrences(db_session, pattern, _START, _START + timedelta(days=21))

    assert result == _mondays(datetime(2026, 3, 9, utc_hour, 0, tzinfo=UTC), 3)
    assert all(occ.tzinfo is not None for occ in result)


async def test_skipped_occurrence_is_left_out(db_session: AsyncSession, make_weekly, author: User) -> None:
    pattern = await make_weekly()
    skipped = datetime(2026, 3, 16, 9, 0, tzinfo=UTC)
    await _service.skip_occurrence(db_session, pattern, skipped, author)
    await db_session.commit()

    result = await _service.upcoming_occurrences(db_session, pattern, _START, _START + timedelta(days=21))

    assert result == [datetime(2026, 3, 9, 9, 0, tzinfo=UTC), datetime(2026, 3, 23, 9, 0, tzinfo=UTC)]


@pytest.mark.parametrize(
    ("exclude_generated", "expected"),
    [
        (False, _mondays(datetime(2026, 3, 9, 9, 0, tzinfo=UTC), 3)),
        (True, _mondays(datetime(2026, 3, 16, 9, 0, tzinfo=UTC), 2)),
    ],
    ids=["include-generated", "exclude-generated"],
)
async def test_exclude_generated(
    db_session: AsyncSession, make_weekly, author: User, exclude_generated: bool, expected: list[datetime]
) -> None:
    """An occurrence whose issue the reader sees is dropped only with ``exclude_generated_for``."""
    pattern = await make_weekly(dtstart=datetime(2026, 3, 2, 9, 0, tzinfo=UTC), creation_lead_time_days=7)
    # Fixed mode up to now + 7 days generates the 2026-03-02 and 2026-03-09 issues.
    created = await _service.materialize(db_session, pattern, _START)
    await db_session.commit()
    assert [i.original_occurrence_at for i in created] == _mondays(datetime(2026, 3, 2, 9, 0, tzinfo=UTC), 2)

    result = await _service.upcoming_occurrences(
        db_session,
        pattern,
        _START,
        _START + timedelta(days=21),
        exclude_generated_for=author if exclude_generated else None,
    )

    assert result == expected


async def test_window_is_capped_at_max_lead_time(db_session: AsyncSession, make_weekly) -> None:
    pattern = await make_weekly()
    cap = get_settings().recurring_tasks_max_lead_time_days

    result = await _service.upcoming_occurrences(db_session, pattern, _START, _START + timedelta(days=cap + 365))

    capped = await _service.upcoming_occurrences(db_session, pattern, _START, _START + timedelta(days=cap))
    assert result == capped
    assert result[-1] <= _START + timedelta(days=cap)
    assert result[0] == datetime(2026, 3, 9, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "end",
    [_START, _START - timedelta(days=1), _START + timedelta(days=4)],
    ids=["zero-length", "end-before-start", "no-monday-inside"],
)
async def test_empty_window(db_session: AsyncSession, make_weekly, end: datetime) -> None:
    pattern = await make_weekly()

    assert await _service.upcoming_occurrences(db_session, pattern, _START, end) == []


async def test_window_bounds_are_inclusive(db_session: AsyncSession, make_weekly) -> None:
    """Occurrences exactly on ``start`` and on ``end`` are both included."""
    pattern = await make_weekly()
    start = datetime(2026, 3, 9, 9, 0, tzinfo=UTC)

    result = await _service.upcoming_occurrences(db_session, pattern, start, start + timedelta(days=7))

    assert result == _mondays(start, 2)
    assert await _service.upcoming_occurrences(db_session, pattern, start, start) == [start]


async def test_pattern_ending_inside_window(db_session: AsyncSession, make_weekly) -> None:
    """``until`` inside the window stops the series there."""
    pattern = await make_weekly(until=datetime(2026, 3, 20, 0, 0, tzinfo=UTC))

    result = await _service.upcoming_occurrences(db_session, pattern, _START, _START + timedelta(days=60))

    assert result == _mondays(datetime(2026, 3, 9, 9, 0, tzinfo=UTC), 2)


def test_preview_window_days_defaults_to_lead_time_and_caps() -> None:
    cap = get_settings().recurring_tasks_max_lead_time_days
    pattern = RecurringPattern(creation_lead_time_days=14)

    assert RecurringPatternService.preview_window_days(pattern) == 14
    assert RecurringPatternService.preview_window_days(pattern, 5) == 5
    assert RecurringPatternService.preview_window_days(pattern, cap + 1) == cap
