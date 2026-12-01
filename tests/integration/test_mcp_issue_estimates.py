"""Hour estimates over MCP: set, change and clear them, read them back, and their totals in listings.

``specivo_create_issue`` / ``specivo_update_issue`` take ``estimated_hours``,
``original_estimate_hours`` and ``remaining_estimate_hours`` (0 clears one);
``specivo_show_issue`` and the issue listings show them with the spent
hours, which are people's time entries only (the issue page's "Time logged").
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, PermissionDeniedError, ValidationError
from specivo.mcp.tools import _create_issue, _list_issues, _show_issue, _update_issue
from specivo.mcp.tools.sprints import _list_sprint_issues
from specivo.mcp.tools.versions import _list_version_issues
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.sprint import Sprint
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.models.workflow import WorkflowFieldRule
from specivo.schemas.issue import IssueUpdate
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.workflow_service import _requested_value
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import AdminUserFactory, UserFactory
from tests.factories.version import VersionFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def _member(db: AsyncSession, user: User, project_id: int, name: str, permissions: list[str]) -> None:
    role = Role(name=name, permissions=permissions, builtin=0, issues_visibility="all")
    db.add(role)
    await db.flush()
    member = Member(user_id=user.id, project_id=project_id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> dict:
    db = db_session
    admin = AdminUserFactory.build(login="mcpest_admin", status="active")
    editor = UserFactory.build(login="mcpest_editor", status="active")
    reader = UserFactory.build(login="mcpest_reader", status="active")
    project = ProjectFactory.build(key="MCPEST", identifier="mcpest", name="MCP Estimates", is_public=False)
    status = StatusFactory.build(name="Mcpest New", position=1, category="backlog")
    activity = TimeEntryActivityFactory.build(name="Mcpest Development", is_default=True)
    db.add_all([admin, editor, reader, project, status, activity])
    await db.flush()
    tracker = TrackerFactory.build(name="Mcpest Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Mcpest Normal", position=1, is_default=True)
    version = VersionFactory.build(project_id=project.id, name="Mcpest 1.0")
    sprint = Sprint(project_id=project.id, name="Mcpest Sprint 1")
    db.add_all([tracker, priority, version, sprint])
    await db.flush()
    await _member(
        db, editor, project.id, "Mcpest Editor", ["view_issues", "add_issues", "edit_issues", "view_time_entries"]
    )
    # May read issues but neither edit them nor see time entries.
    await _member(db, reader, project.id, "Mcpest Reader", ["view_issues"])
    await db.commit()
    clear_role_cache(db)
    return {
        "admin": admin,
        "editor": editor,
        "reader": reader,
        "project": project,
        "status": status,
        "tracker": tracker,
        "priority": priority,
        "version": version,
        "sprint": sprint,
        "activity": activity,
    }


async def _issue(db: AsyncSession, w: dict, number: int, subject: str, **fields) -> Issue:
    issue = IssueFactory.build(
        project_id=w["project"].id,
        project_key=w["project"].key,
        sequence_number=number,
        tracker_id=w["tracker"].id,
        status_id=w["status"].id,
        priority_id=w["priority"].id,
        author_id=w["admin"].id,
        subject=subject,
        **fields,
    )
    db.add(issue)
    await db.commit()
    return issue


async def _time(db: AsyncSession, w: dict, issue: Issue, user: User, hours: str, source: str = "manual") -> None:
    db.add(
        TimeEntry(
            project_id=w["project"].id,
            issue_id=issue.id,
            user_id=user.id,
            activity_id=w["activity"].id,
            hours=Decimal(hours),
            spent_on=issue.created_at.date(),
            source=source,
        )
    )
    await db.commit()


async def _reload(db: AsyncSession, issue_id: int) -> Issue:
    issue = (await db.execute(select(Issue).where(Issue.id == issue_id))).scalar_one()
    await db.refresh(issue)
    return issue


# --- create -----------------------------------------------------------------


async def test_create_sets_the_three_estimates(db_session: AsyncSession, world: dict) -> None:
    text = await _create_issue(
        db_session,
        world["editor"],
        "MCPEST",
        world["tracker"].id,
        "Plan the importer",
        estimated_hours=6,
        original_estimate_hours=8.5,
        remaining_estimate_hours=1.25,
    )
    assert "Hours: est 6h, orig 8.5h, rem 1.25h" in text
    issue = (await db_session.execute(select(Issue).where(Issue.subject == "Plan the importer"))).scalar_one()
    assert (issue.estimated_hours, issue.original_estimate, issue.remaining_estimate) == (
        Decimal("6.00"),
        Decimal("8.50"),
        Decimal("1.25"),
    )


async def test_create_does_not_fill_the_original_estimate(db_session: AsyncSession, world: dict) -> None:
    await _create_issue(db_session, world["editor"], "MCPEST", world["tracker"].id, "Only estimated", estimated_hours=3)
    issue = (await db_session.execute(select(Issue).where(Issue.subject == "Only estimated"))).scalar_one()
    assert issue.estimated_hours == Decimal("3.00")
    assert issue.original_estimate is None
    assert issue.remaining_estimate is None


async def test_create_refuses_a_negative_estimate(db_session: AsyncSession, world: dict) -> None:
    with pytest.raises(ValidationError, match="original_estimate_hours"):
        await _create_issue(
            db_session, world["editor"], "MCPEST", world["tracker"].id, "Negative", original_estimate_hours=-1
        )


# --- update -----------------------------------------------------------------


async def test_update_sets_changes_and_journals_estimates(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(db_session, world, 1, "Estimate me")
    text = await _update_issue(
        db_session, world["editor"], issue.display_key, estimated_hours=4, remaining_estimate_hours=2.5
    )
    assert "Hours: est 4h, rem 2.5h" in text
    issue = await _reload(db_session, issue.id)
    assert issue.estimated_hours == Decimal("4.00")
    assert issue.original_estimate is None
    assert issue.remaining_estimate == Decimal("2.50")

    await _update_issue(db_session, world["editor"], issue.display_key, remaining_estimate_hours=1)
    issue = await _reload(db_session, issue.id)
    # Only the given estimate changes.
    assert (issue.estimated_hours, issue.remaining_estimate) == (Decimal("4.00"), Decimal("1.00"))

    details = (
        await db_session.execute(
            select(JournalDetail.prop_key, JournalDetail.old_value, JournalDetail.new_value)
            .join(Journal, Journal.id == JournalDetail.journal_id)
            .where(Journal.issue_id == issue.id, JournalDetail.prop_key == "remaining_estimate")
            .order_by(JournalDetail.id)
        )
    ).all()
    assert [(d.old_value, d.new_value) for d in details] == [(None, "2.50"), ("2.50", "1.00")]


async def test_zero_clears_an_estimate(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(
        db_session,
        world,
        2,
        "Clear me",
        estimated_hours=Decimal("5"),
        original_estimate=Decimal("5"),
        remaining_estimate=Decimal("2"),
    )
    text = await _update_issue(
        db_session,
        world["editor"],
        issue.display_key,
        estimated_hours=0,
        original_estimate_hours=0,
        remaining_estimate_hours=0,
    )
    assert "Hours: no estimates" in text
    issue = await _reload(db_session, issue.id)
    assert (issue.estimated_hours, issue.original_estimate, issue.remaining_estimate) == (None, None, None)


async def test_update_refuses_a_negative_estimate_and_changes_nothing(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(db_session, world, 3, "Keep me", estimated_hours=Decimal("2"))
    with pytest.raises(ValidationError, match="estimated_hours"):
        await _update_issue(db_session, world["editor"], issue.display_key, estimated_hours=-0.5, subject="Changed")
    issue = await _reload(db_session, issue.id)
    assert issue.estimated_hours == Decimal("2.00")
    assert issue.subject == "Keep me"


async def test_update_without_edit_issues_is_refused(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(db_session, world, 4, "Not yours")
    with pytest.raises(PermissionDeniedError):
        await _update_issue(db_session, world["reader"], issue.display_key, estimated_hours=3)
    issue = await _reload(db_session, issue.id)
    assert issue.estimated_hours is None


@pytest.mark.parametrize("value", [100_000_000, float("inf"), 0.001])
async def test_update_refuses_estimates_out_of_range(db_session: AsyncSession, world: dict, value: float) -> None:
    issue = await _issue(db_session, world, 8, "Range", estimated_hours=Decimal("2"))
    with pytest.raises(ValidationError, match="estimated_hours"):
        await _update_issue(db_session, world["editor"], issue.display_key, estimated_hours=value)
    issue = await _reload(db_session, issue.id)
    assert issue.estimated_hours == Decimal("2.00")


# --- the service: an explicit null clears, an omitted estimate stays -----------


async def test_service_clears_an_estimate_sent_as_null_and_keeps_omitted_ones(
    db_session: AsyncSession, world: dict
) -> None:
    issue = await _issue(db_session, world, 5, "Service", estimated_hours=Decimal("3"), original_estimate=Decimal("4"))
    data = IssueUpdate(original_estimate=None, lock_version=issue.lock_version)
    await IssueService().update(db_session, issue, data, world["admin"])
    issue = await _reload(db_session, issue.id)
    assert issue.original_estimate is None
    assert issue.estimated_hours == Decimal("3.00")


async def _readonly_estimate(db: AsyncSession, w: dict) -> None:
    role_id = (await db.execute(select(Role.id).where(Role.name == "Mcpest Editor"))).scalar_one()
    db.add(
        WorkflowFieldRule(
            tracker_id=w["tracker"].id,
            role_id=role_id,
            status_id=w["status"].id,
            field_name="estimated_hours",
            rule="readonly",
        )
    )
    await db.commit()


async def test_a_null_for_a_zero_estimated_hours_is_no_change(db_session: AsyncSession, world: dict) -> None:
    """The edit form sends null for a zero estimate: neither a readonly rule nor the history sees a change."""
    issue = await _issue(db_session, world, 9, "Zero estimate", estimated_hours=Decimal("0"))
    await _readonly_estimate(db_session, world)
    data = IssueUpdate(subject="Zero estimate, renamed", estimated_hours=None, lock_version=issue.lock_version)
    await IssueService().update(db_session, issue, data, world["editor"])
    issue = await _reload(db_session, issue.id)
    assert issue.subject == "Zero estimate, renamed"
    assert issue.estimated_hours == Decimal("0.00")
    keys = (
        await db_session.execute(
            select(JournalDetail.prop_key)
            .join(Journal, Journal.id == JournalDetail.journal_id)
            .where(Journal.issue_id == issue.id)
        )
    ).scalars()
    assert "estimated_hours" not in set(keys)


async def test_a_readonly_rule_refuses_clearing_an_estimate(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(db_session, world, 10, "Locked estimate", estimated_hours=Decimal("3"))
    await _readonly_estimate(db_session, world)
    with pytest.raises(AppError, match="estimated_hours"):
        await _update_issue(db_session, world["editor"], issue.display_key, estimated_hours=0)


async def test_workflow_field_rules_see_an_explicit_null_estimate_as_a_change() -> None:
    assert _requested_value(IssueUpdate(remaining_estimate=None, lock_version=1), "remaining_estimate") == (True, None)
    assert _requested_value(IssueUpdate(lock_version=1), "remaining_estimate") == (False, None)


# --- show_issue -------------------------------------------------------------


async def test_show_issue_lists_estimates_and_peoples_spent_hours(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(
        db_session,
        world,
        6,
        "Shown",
        estimated_hours=Decimal("6"),
        original_estimate=Decimal("8.50"),
        remaining_estimate=Decimal("0.00"),
    )
    await _time(db_session, world, issue, world["editor"], "1.5")
    # Agent-logged time is not spent hours.
    await _time(db_session, world, issue, world["editor"], "5", source="mcp")
    text = await _show_issue(db_session, world["editor"], issue.display_key, metadata_only=True)
    assert "Estimated hours: 6h" in text
    assert "Original estimate hours: 8.5h" in text
    # Zero hours left is worth saying.
    assert "Remaining estimate hours: 0h" in text
    assert "Spent hours: 1.5h (people's logged time)" in text


async def test_show_issue_without_estimates_or_time_permission(db_session: AsyncSession, world: dict) -> None:
    issue = await _issue(db_session, world, 7, "Bare")
    await _time(db_session, world, issue, world["editor"], "2")
    text = await _show_issue(db_session, world["reader"], issue.display_key, metadata_only=True)
    assert "estimate" not in text.lower()
    assert "Spent hours" not in text


# --- listings ---------------------------------------------------------------


async def _three_planned_issues(db: AsyncSession, w: dict, **where) -> list[Issue]:
    a = await _issue(
        db, w, 11, "First", estimated_hours=Decimal("4"), original_estimate=Decimal("5"),
        remaining_estimate=Decimal("2"), **where,
    )  # fmt: skip
    b = await _issue(db, w, 12, "Second", estimated_hours=Decimal("2.5"), **where)
    c = await _issue(db, w, 13, "Third", **where)
    await _time(db, w, a, w["editor"], "1.5")
    await _time(db, w, b, w["editor"], "0.5")
    await _time(db, w, b, w["editor"], "9", source="mcp")
    return [a, b, c]


async def test_version_listing_shows_hours_per_issue_and_totals(db_session: AsyncSession, world: dict) -> None:
    await _three_planned_issues(db_session, world, fixed_version_id=world["version"].id)
    # The totals cover the whole version, not just this page.
    text = await _list_version_issues(db_session, world["editor"], "MCPEST", world["version"].id, limit=1)
    assert "Hours (3 issues): estimated 6.5h, original 5h, remaining 2h, spent 2h" in text
    assert "MCPEST-11" in text and "[hours: est 4h, orig 5h, rem 2h, spent 1.5h]" in text
    assert "MCPEST-12" not in text

    full = await _list_version_issues(db_session, world["editor"], "MCPEST", world["version"].id, fields="full")
    assert "MCPEST-12" in full and "[hours: est 2.5h, spent 0.5h]" in full
    third = next(line for line in full.splitlines() if "MCPEST-13" in line)
    assert "[hours:" not in third

    minimal = await _list_version_issues(db_session, world["editor"], "MCPEST", world["version"].id, fields="minimal")
    assert "Hours (" not in minimal and "[hours:" not in minimal


async def test_version_listing_hides_spent_hours_without_the_permission(db_session: AsyncSession, world: dict) -> None:
    await _three_planned_issues(db_session, world, fixed_version_id=world["version"].id)
    text = await _list_version_issues(db_session, world["reader"], "MCPEST", world["version"].id)
    assert "Hours (3 issues): estimated 6.5h, original 5h, remaining 2h" in text
    assert "spent" not in text


async def test_sprint_and_backlog_listings_show_hours_and_totals(db_session: AsyncSession, world: dict) -> None:
    await _three_planned_issues(db_session, world, sprint_id=world["sprint"].id)
    await _issue(db_session, world, 14, "Backlog item", estimated_hours=Decimal("1"))
    text = await _list_sprint_issues(db_session, world["editor"], "MCPEST", world["sprint"].id)
    assert "Hours (3 issues): estimated 6.5h, original 5h, remaining 2h, spent 2h" in text
    assert "[hours: est 2.5h, spent 0.5h]" in text

    backlog = await _list_sprint_issues(db_session, world["editor"], "MCPEST", 0)
    assert "Hours (1 issue): estimated 1h, original 0h, remaining 0h, spent 0h" in backlog
    assert "[hours: est 1h]" in backlog


async def test_list_issues_shows_hours_and_totals_of_the_filtered_list(db_session: AsyncSession, world: dict) -> None:
    await _three_planned_issues(db_session, world)
    text = await _list_issues(db_session, world["editor"], "MCPEST", limit=1, sort="id:asc")
    assert "Hours (3 issues): estimated 6.5h, original 5h, remaining 2h, spent 2h" in text
    assert "[hours: est 4h, orig 5h, rem 2h, spent 1.5h]" in text
