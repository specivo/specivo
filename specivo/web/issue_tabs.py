"""The counts on the issue page's tab labels, read in one query.

The tabs' contents (Development, Time, AI usage, Agents, Attachments, ...)
are loaded by their own htmx partials when a tab is opened, so the page only
needs the number on each label, and for the Time tab the hours logged that
the sidebar shows (people's spent hours, and agent-logged hours beside
them). Every count here is a scalar subquery of a single ``SELECT``,
filtered by the same visibility rules as the tab it labels, and each is left
out when the reader does not get that tab.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from specivo.models.repository import IssueCommitLink, IssuePullRequestLink
from specivo.models.time_entry import TimeEntry

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.models.user import User


@dataclass(frozen=True)
class IssueTabCounts:
    """The numbers on the tab labels (0 hides a count; the Development tab is hidden at 0)."""

    development: int = 0
    time_entries: int = 0
    #: People's hours (the issue's spent hours); agent-logged hours are ``agent_time_logged``.
    time_logged: Decimal = Decimal(0)
    agent_time_logged: Decimal = Decimal(0)
    ai_usage: int = 0
    agent_blocks: int = 0
    # Not a tab count: the project's active sprint, for the sprint board link
    # in the side navigation, read in the same query.
    active_sprint_id: int | None = None
    # Not tab counts either: the description card's History button.
    description_versions: int = 0
    latest_description_id: int | None = None


def _count(stmt: Any) -> Any:
    return select(func.count()).select_from(stmt.subquery()).scalar_subquery()


async def _page_columns(
    db: AsyncSession, user: User, project: Project, issue: Issue, active_sprint: bool, description_history: bool
) -> dict[str, Any]:
    """What the page needs besides the tab counts, read in the same query."""
    columns: dict[str, Any] = {}
    if active_sprint:
        from specivo.models.sprint import Sprint

        columns["active_sprint_id"] = (
            select(Sprint.id)
            .where(Sprint.project_id == project.id, Sprint.status == "active")
            .order_by(Sprint.id)
            .limit(1)
            .scalar_subquery()
        )
    if description_history:
        from specivo.services.issue_description_history import description_history_columns

        columns |= await description_history_columns(db, issue, user)
    return columns


async def issue_tab_counts(
    db: AsyncSession,
    user: User,
    project: Project,
    issue: Issue,
    *,
    development: bool,
    time_entries: bool,
    ai_usage: bool,
    agents: bool,
    active_sprint: bool = False,
    description_history: bool = False,
) -> IssueTabCounts:
    """The tab counts *user* sees on *issue*'s page, for the tabs they get.

    - Development: linked pull requests plus linked commits (as
      the count the tab body shows).
    - Time: the entries the reader may read and the hours they add up to,
      people's and agent-logged apart (``agent_logged_clause``).
    - AI usage: the entries the tab lists by default (the issue and its
      sub-issues, excluded entries left out, as the reader may read them).
    - Agents: the blocks the tab lists by default (the session trees with a
      visible ``worked`` link to the issue or a visible sub-issue), one
      scalar subquery in the same query.

    With *active_sprint*, the project's active sprint id rides along; with
    *description_history*, the description versions the reader may read.
    """
    columns = await _page_columns(db, user, project, issue, active_sprint, description_history)
    if development:
        columns["commits"] = _count(select(IssueCommitLink.commit_id).where(IssueCommitLink.issue_id == issue.id))
        columns["pull_requests"] = _count(
            select(IssuePullRequestLink.pull_request_id).where(IssuePullRequestLink.issue_id == issue.id)
        )
    if time_entries:
        from specivo.services.time_entry_service import TimeEntryService, agent_logged_clause

        entries = select(TimeEntry.hours, agent_logged_clause().label("agent")).where(TimeEntry.issue_id == issue.id)
        clause = await TimeEntryService().visible_entries_clause(db, user, project)
        if clause is not None:
            entries = entries.where(clause)
        sub = entries.subquery()
        columns["time_entries"] = select(func.count()).select_from(sub).scalar_subquery()
        columns["time_logged"] = select(
            func.coalesce(func.sum(sub.c.hours).filter(sub.c.agent.is_(False)), 0)
        ).scalar_subquery()
        columns["agent_time_logged"] = select(
            func.coalesce(func.sum(sub.c.hours).filter(sub.c.agent.is_(True)), 0)
        ).scalar_subquery()
    if ai_usage:
        from specivo.models.ai_usage_entry import AiUsageEntry
        from specivo.services.ai_usage_service import AiUsageService

        conditions = await AiUsageService().entry_conditions(
            db, user, project=project, excluded=False, issue_tree_id=issue.id
        )
        columns["ai_usage"] = _count(select(AiUsageEntry.id).where(*conditions))
    if agents:
        from specivo.services.agent_timeline_service import AgentTimelineService

        columns["agent_sessions"] = await AgentTimelineService().block_count(db, user, project, issue)
    if not columns:
        return IssueTabCounts()

    row = (await db.execute(select(*(value.label(name) for name, value in columns.items())))).one()._mapping
    # One block per session tree that worked on the issue or a visible sub-issue (the tab's default view).
    agent_blocks = int(row.get("agent_sessions") or 0)
    return IssueTabCounts(
        development=int(row.get("commits") or 0) + int(row.get("pull_requests") or 0),
        time_entries=int(row.get("time_entries") or 0),
        time_logged=Decimal(row.get("time_logged") or 0),
        agent_time_logged=Decimal(row.get("agent_time_logged") or 0),
        ai_usage=int(row.get("ai_usage") or 0),
        agent_blocks=agent_blocks,
        active_sprint_id=row.get("active_sprint_id"),
        description_versions=int(row.get("description_versions") or 0),
        latest_description_id=row.get("latest_description_id"),
    )
