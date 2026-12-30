"""Issue tracking off hides a project's issues from administrators on the surfaces beside the issue routes.

World: a global administrator, project ``MOA`` with issue tracking on and
project ``MOB`` with it off, one issue in each, and time and AI usage entries
of another person on both issues and on no issue. Each surface is read as the
administrator: the ``MOB`` issue (and what rides on it) is absent, the ``MOA``
one present, as a positive control.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.project import Project
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.services.activity_lookups import activity_lookup_maps
from specivo.services.ai_usage_service import AiUsageService
from specivo.services.attachment_service import AttachmentService
from specivo.services.dashboard_service import load_scope
from specivo.services.project_service import ProjectService
from specivo.services.time_entry_service import TimeEntryService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@dataclass
class World:
    admin: User
    on: Project
    off: Project
    issue_on: Issue
    issue_off: Issue
    times: dict[str, int]
    usage: dict[str, int]


def _usage(user: User, project: Project, issue: Issue | None) -> AiUsageEntry:
    return AiUsageEntry(
        user_id=user.id,
        reporter_user_id=user.id,
        project_id=project.id,
        issue_id=issue.id if issue is not None else None,
        source="manual",
        tool_slug="claude-code",
        model="lab-model-1",
        usage_date=date(2026, 1, 15),
        priced_at=datetime(2026, 1, 15, tzinfo=UTC),
    )


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    admin = AdminUserFactory.build(login="moa_admin", status="active")
    pat = UserFactory.build(login="moa_pat", status="active")
    on = ProjectFactory.build(key="MOA", identifier="moa")
    off = ProjectFactory.build(key="MOB", identifier="mob", modules=())
    status = StatusFactory.build(name="MOA New")
    priority = PriorityFactory.build(name="MOA Normal")
    activity = TimeEntryActivityFactory.build()
    db.add_all([admin, pat, on, off, status, priority, activity])
    await db.flush()
    tracker = TrackerFactory.build(name="MOA Task", default_status_id=status.id)
    db.add(tracker)
    await db.flush()
    issues = {}
    for project in (on, off):
        issues[project.key] = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=1,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=pat.id,
        )
    db.add_all(issues.values())
    await db.flush()
    targets = {"on": (on, issues["MOA"]), "off": (off, issues["MOB"]), "none": (off, None)}
    time_rows = {
        name: TimeEntry(
            project_id=project.id,
            issue_id=issue.id if issue else None,
            user_id=pat.id,
            activity_id=activity.id,
            hours=1,
            spent_on=date(2026, 1, 15),
        )
        for name, (project, issue) in targets.items()
    }
    usage_rows = {name: _usage(pat, project, issue) for name, (project, issue) in targets.items()}
    db.add_all([*time_rows.values(), *usage_rows.values()])
    await db.commit()
    return World(
        admin,
        on,
        off,
        issues["MOA"],
        issues["MOB"],
        {name: row.id for name, row in time_rows.items()},
        {name: row.id for name, row in usage_rows.items()},
    )


def _names(ids: dict[str, int], found: set[int]) -> set[str]:
    return {name for name, row_id in ids.items() if row_id in found}


async def test_history_hides_the_key_of_an_issue_in_a_project_with_issue_tracking_off(
    db_session: AsyncSession, world: World
) -> None:
    journal = Journal(
        details=[JournalDetail(property="relation", prop_key="relates", new_value=v) for v in ("MOA-1", "MOB-1")]
    )
    names = await activity_lookup_maps(db_session, world.admin, [journal])
    assert [names.hides(detail, anonymous=False) for detail in journal.details] == [False, True]


async def test_time_entries_on_such_an_issue_are_hidden_from_an_administrator(
    db_session: AsyncSession, world: World
) -> None:
    clause = await TimeEntryService().visible_entries_clause_any(db_session, world.admin)
    assert clause is not None
    stmt = select(TimeEntry.id).where(TimeEntry.id.in_(world.times.values()), clause)
    assert _names(world.times, set(await db_session.scalars(stmt))) == {"on", "none"}


async def test_ai_usage_on_such_an_issue_is_hidden_from_an_administrator(
    db_session: AsyncSession, world: World
) -> None:
    service = AiUsageService()
    any_clause = await service.visible_entries_clause_any(db_session, world.admin)
    assert any_clause is not None
    stmt = select(AiUsageEntry.id).where(AiUsageEntry.id.in_(world.usage.values()), any_clause)
    assert _names(world.usage, set(await db_session.scalars(stmt))) == {"on", "none"}

    off_clause = await service.visible_entries_clause(db_session, world.admin, world.off)
    assert off_clause is not None
    stmt = select(AiUsageEntry.id).where(
        AiUsageEntry.id.in_(world.usage.values()), AiUsageEntry.project_id == world.off.id, off_clause
    )
    assert _names(world.usage, set(await db_session.scalars(stmt))) == {"none"}
    # In MOA, whose module is on, nothing is hidden: no clause, so reports keep the daily rollup.
    assert await service.visible_entries_clause(db_session, world.admin, world.on) is None


async def test_with_no_project_s_issue_tracking_off_an_administrator_keeps_the_rollup(
    db_session: AsyncSession, world: World
) -> None:
    """The spend reports and budgets read the daily rollup, not the raw entries: only deleted projects are left out."""
    from specivo.models.project import EnabledModule
    from specivo.services.ai_usage_rollup import usage_source

    db_session.add(EnabledModule(project_id=world.off.id, name="issue_tracking"))
    await db_session.flush()
    service = AiUsageService()
    clause = await service.visible_entries_clause_any(db_session, world.admin)
    assert clause is not None and usage_source([clause]).rollup is True
    assert set(await db_session.scalars(select(AiUsageEntry.id).where(clause))) >= set(world.usage.values())
    assert await service.visible_entries_clause(db_session, world.admin, world.off) is None


async def test_project_counts_files_and_the_dashboard_leave_such_an_issue_out(
    db_session: AsyncSession, world: World
) -> None:
    stats = await ProjectService().load_project_stats(db_session, [world.on.id, world.off.id], reader=world.admin)
    assert (stats[world.on.id]["open_count"], stats[world.off.id]["open_count"]) == (1, 0)

    files = AttachmentService()
    assert await files.can_view_container(db_session, world.admin, "Issue", world.issue_on.id)
    assert not await files.can_view_container(db_session, world.admin, "Issue", world.issue_off.id)

    scope = await load_scope(db_session, world.admin)
    visible = set(await db_session.scalars(scope.visible_issue_ids()))
    assert world.issue_on.id in visible and world.issue_off.id not in visible


async def test_with_no_entry_on_a_hidden_issue_the_administrator_keeps_the_rollup(
    db_session: AsyncSession, world: World
) -> None:
    """MOB's module stays off, but once no entry sits on one of its issues nothing is hidden."""
    from sqlalchemy import delete

    from specivo.services.ai_usage_rollup import usage_source

    service = AiUsageService()
    hidden = await service.visible_entries_clause_any(db_session, world.admin)
    assert hidden is not None and usage_source([hidden]).rollup is False
    await db_session.execute(delete(AiUsageEntry).where(AiUsageEntry.id == world.usage["off"]))
    await db_session.flush()
    clause = await service.visible_entries_clause_any(db_session, world.admin)
    assert clause is not None and usage_source([clause]).rollup is True
    assert await service.visible_entries_clause(db_session, world.admin, world.off) is None


async def test_an_administrator_still_reads_its_own_entry_on_such_an_issue(
    db_session: AsyncSession, world: World
) -> None:
    own = _usage(world.admin, world.off, world.issue_off)
    db_session.add(own)
    await db_session.flush()
    clause = await AiUsageService().visible_entries_clause_any(db_session, world.admin)
    assert clause is not None
    found = set(await db_session.scalars(select(AiUsageEntry.id).where(AiUsageEntry.id == own.id, clause)))
    assert found == {own.id}
