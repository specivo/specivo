"""Reading agent work activity: who may see which rows.

An activity has no project, issue or visibility of its own: it is visible
exactly when its anchor usage entry is, under the AI usage rules
(:meth:`AiUsageService.visible_entries_clause`): ``view_ai_usage`` with the
role's AI usage visibility, one's own entries always, entries on issues the
reader cannot see never. A reader who may not read the entry does not see its
activity, and activity on a private issue is hidden with it.

Surfaces add their own gate on top: the Agents tab of an issue needs
``manage_project`` (its steps come from audit rows), and REST and MCP reads use
the same two conditions. Nothing of it is shown on the Time tab or in spend
reports.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.ai_usage_service import AiUsageService

_usage = AiUsageService()


class AgentActivityService:
    """Visibility of agent work activity, through its anchor usage entries."""

    async def visible_clause(self, session: AsyncSession, viewer: User, project: Project) -> ColumnElement[bool]:
        """The predicate on :class:`AgentWorkActivity` for *project*'s activity *viewer* may read."""
        entries: list[ColumnElement[bool]] = [AiUsageEntry.project_id == project.id]
        clause = await _usage.visible_entries_clause(session, viewer, project)
        if clause is not None:
            entries.append(clause)
        return AgentWorkActivity.usage_entry_id.in_(select(AiUsageEntry.id).where(*entries))

    async def for_entries(
        self, session: AsyncSession, viewer: User, project: Project, entry_ids: Sequence[int]
    ) -> list[AgentWorkActivity]:
        """The activity anchored to *entry_ids* (entries of *project*) that *viewer* may read.

        Ordered by anchor entry, then main thread before subagents, then thread id.
        """
        if not entry_ids:
            return []
        stmt = (
            select(AgentWorkActivity)
            .where(
                AgentWorkActivity.usage_entry_id.in_(list(entry_ids)),
                await self.visible_clause(session, viewer, project),
            )
            .order_by(
                AgentWorkActivity.usage_entry_id,
                AgentWorkActivity.thread_kind,
                AgentWorkActivity.thread.nulls_first(),
                AgentWorkActivity.id,
            )
        )
        return list((await session.execute(stmt)).scalars().all())
