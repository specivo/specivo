"""The figures shown next to agent session rows: measured time, usage, work activity and active days.

One place decides which figures a row shows, so the web list, the REST list
and detail and the MCP list agree:

- A **stub** (a row without a visible link of its own, shown only so its
  visible children have a place) shows none of them.
- A **subagent** shows its own thread's work and its time: exact when every
  activity row of the thread carried ``active_seconds``, else "about" (the
  length of its reported active spans). It never shows the client session's
  measured time or usage totals; when the reporter sent its tokens by model it
  shows its **breakdown** of that usage (``agent_thread_usage``). A subagent of
  a stub main row keeps its own thread work and time, but no breakdown (the
  usage is the stub's).
- A **main row** or a child client session shows its client session's
  measured time, usage and work in the project.

Every figure follows the AI usage rules and never counts an entry of an issue
the reader cannot see (``agent_work_session_reads``). A page of rows costs a
fixed number of queries: usage (1), measured time (2) and activity (1), and
one more for the breakdowns when a listed subagent reported usage by model.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import Date, cast, func, select, union
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import THREAD_SUBAGENT
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import agent_work_session_reads as reads

if TYPE_CHECKING:
    from specivo.services.agent_session_usage import SessionUsage
    from specivo.services.agent_thread_usage import ThreadUsage
    from specivo.services.agent_time_service import AgentTotals

#: Active days a session detail lists at most (the newest).
DAYS_MAX = 400


@dataclass
class SessionFigures:
    """Usage, measured time and work activity of a page of rows, keyed as ``reads`` keys them."""

    usage: dict[reads.ClientKey, SessionUsage] = field(default_factory=dict)
    measured: dict[reads.ClientKey, AgentTotals] = field(default_factory=dict)
    by_thread: dict[reads.ThreadKey, reads.ThreadWork] = field(default_factory=dict)
    by_session: dict[reads.ClientKey, reads.ThreadWork] = field(default_factory=dict)
    #: Subagents' breakdowns of their client session's usage, by thread.
    thread_usage: dict[reads.ThreadKey, ThreadUsage] = field(default_factory=dict)

    @staticmethod
    def _session_key(member: reads.Member) -> reads.ClientKey | None:
        """The client session whose usage and measured time *member* shows; none for a stub or a subagent."""
        if not member.links or member.is_subagent:
            return None
        return reads.client_key(member.row)

    def usage_of(self, member: reads.Member) -> SessionUsage | None:
        key = self._session_key(member)
        return self.usage.get(key) if key is not None else None

    def measured_of(self, member: reads.Member) -> AgentTotals | None:
        key = self._session_key(member)
        totals = self.measured.get(key) if key is not None else None
        return totals if totals is not None and totals.measured else None

    def work_of(self, member: reads.Member) -> reads.ThreadWork | None:
        """Its thread's work (a subagent) or its client session's (a main row); none for a stub."""
        if not member.links:
            return None
        if member.is_subagent:
            thread = reads.thread_key_of(member.row)
            work = self.by_thread.get(thread) if thread is not None else None
        else:
            key = reads.client_key(member.row)
            work = self.by_session.get(key) if key is not None else None
        return work if work is not None and work.rows else None

    def about_seconds(self, member: reads.Member) -> int | None:
        """A subagent's time "about": the length of its reported active spans; none for any other row."""
        if not member.is_subagent:
            return None
        work = self.work_of(member)
        return work.span_seconds if work is not None and work.span_seconds else None

    def thread_time(self, member: reads.Member) -> tuple[int, bool] | None:
        """A subagent's time as ``(seconds, approximate)``: exact when measured on every row, else "about"."""
        if not member.is_subagent:
            return None
        work = self.work_of(member)
        if work is None:
            return None
        if work.active_seconds is not None:
            return work.active_seconds, False
        return (work.span_seconds, True) if work.span_seconds else None

    def usage_breakdown_of(self, member: reads.Member) -> ThreadUsage | None:
        """A subagent's tokens and cost (its breakdown of the session's usage); none for any other row."""
        if not member.is_subagent or not member.links or member.main_stub:
            return None
        thread = reads.thread_key_of(member.row)
        return self.thread_usage.get(thread) if thread is not None else None


async def figures_for(
    session: AsyncSession, viewer: User, project: Project, members: Iterable[reads.Member]
) -> SessionFigures:
    """The figures of *members* for *viewer* in *project* (four queries, none without a client session)."""
    from specivo.services.agent_session_usage import usage_by_session

    rows = [m for m in members if m.links]
    sessions = [key for m in rows if not m.is_subagent and (key := reads.client_key(m.row)) is not None]
    # A subagent's thread work is read with its client session's rows, also when its main row is a stub.
    threads = [key for m in rows if m.is_subagent and (key := reads.client_key(m.row)) is not None]
    figures = SessionFigures()
    if sessions:
        figures.usage = await usage_by_session(session, viewer, sessions, project)
        figures.measured = await reads.measured_by_session(session, viewer, project, sessions)
    if sessions or threads:
        figures.by_thread, figures.by_session = await reads.work_by_thread(
            session, viewer, project, [*sessions, *threads]
        )
        from specivo.services.agent_thread_usage import thread_usage

        # A subagent of a stub main row gets none: the usage it would break down is the stub's.
        priced = [thread for m in rows if m.is_subagent and not m.main_stub and (thread := reads.thread_key_of(m.row))]
        figures.thread_usage = await thread_usage(
            session, viewer, project, priced, figures.by_thread, figures.by_session
        )
    return figures


async def session_days(session: AsyncSession, viewer: User, project: Project, scope: reads.SessionScope) -> list[date]:
    """The UTC days with visible activity of the session of *scope*, oldest first (one query).

    A main row: the days of its client session's usage entries and work
    activity in the project that the reader may read, and of its steps the
    reader sees (the session page's steps). A subagent: the days of its own
    thread's work activity. A stub: none.
    """
    if scope.stub:
        return []
    row = scope.row
    where = await reads.activity_where(session, viewer, project)
    key = reads.client_key(row)
    parts = []
    if key is not None:
        activity = (
            select(AgentWorkActivity.usage_date.label("day"))
            .join(AiUsageEntry, AiUsageEntry.id == AgentWorkActivity.usage_entry_id)
            .where(
                AgentWorkActivity.user_id == key[0],
                AgentWorkActivity.external_session_id == key[1],
                *where,
            )
        )
        if row.thread_kind == THREAD_SUBAGENT:
            activity = activity.where(
                AgentWorkActivity.thread_kind == THREAD_SUBAGENT, AgentWorkActivity.thread == row.thread
            )
        parts.append(activity)
    if row.thread_kind != THREAD_SUBAGENT and scope.shows_own_work:
        if key is not None:
            parts.append(
                select(AiUsageEntry.usage_date.label("day")).where(
                    AiUsageEntry.user_id == key[0], AiUsageEntry.external_session_id == key[1], *where
                )
            )
        windows = scope.step_windows
        if not windows.empty:
            from specivo.services.agent_session_service import PROJECT_FREE_TOOLS
            from specivo.services.security_audit_service import project_rows_clause

            steps = [windows.clause(), project_rows_clause(project.id, PROJECT_FREE_TOOLS, None)]
            hidden = await reads.hidden_steps_clause(session, viewer)
            if hidden is not None:
                steps.append(hidden)
            parts.append(
                select(cast(func.timezone("UTC", SecurityAuditLog.created_at), Date).label("day")).where(*steps)
            )
    if not parts:
        return []
    days = union(*parts).subquery("session_days")
    found = await session.execute(select(days.c.day).order_by(days.c.day.desc()).limit(DAYS_MAX))
    return sorted(found.scalars().all())


__all__ = ["DAYS_MAX", "SessionFigures", "figures_for", "session_days"]
