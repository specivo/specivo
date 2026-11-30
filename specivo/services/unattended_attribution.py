"""The issue an unattended agent session created, as the issue its usage belongs to.

A scheduled agent run (a Hermes cron job) often does its work and creates one
issue at the end, through MCP ``specivo_create_issue``, without ever marking
it: no active status, no self-assignment, no declaration. Its usage then has
no issue. The rule here closes that gap, and only for such runs:

- the client session is **unattended**: the usage record says so
  (``unattended``), or one of its windows was started by an event receiver
  with ``platform`` ``cron`` (Hermes ``on_session_start``);
- the session marked **no** issue: none of its windows has a mark
  (``agent_session_marks``) or a current issue;
- the session **created exactly one** issue: its windows' audit rows hold one
  ``issue_created`` call.

Then that issue counts as the session's mark for the whole session. With two
created issues, any real mark, or an attended (interactive) session, nothing
changes: interactive sessions often create follow-up issues they do not work
on.

"The session" is every window of the account that declares the client session
id, and the windows below them (``parent_session_id``, a Hermes subagent).
Only *user_id*'s windows and audit rows are read, so another account's rows
never count, whatever ids they carry. The issue is looked up as *user_id* sees
it now (a moved issue is found by its old key); callers still check that the
usage may be logged there, as for every inferred issue.

The ingest uses it as part of step 2 (``mcp_session``), and
:func:`backfill_unattended_entries` applies it to entries stored before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import Select, exists, select

from specivo.core.exceptions import AppError
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import AgentSessionMark
from specivo.models.ai_usage_entry import MANUAL_ATTRIBUTION, AiUsageEntry
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

#: How many generations of windows below the declared ones are followed (as ``LINEAGE_MAX_DEPTH``).
MAX_DEPTH = 10
#: The receiver's ``platform`` of a scheduled run.
CRON_PLATFORM = "cron"
#: Audit rows are partitioned by time: read from a little before the session's first window.
_AUDIT_SLACK = timedelta(minutes=5)
#: The attribution method an issue found here is stored with: it comes from the MCP session.
METHOD = "mcp_session"


async def session_windows(session: AsyncSession, user_id: int, external_id: str) -> list[AgentSession]:
    """*user_id*'s windows that declare *external_id*, and the windows below them."""
    found = list(
        (
            await session.execute(
                select(AgentSession).where(
                    AgentSession.user_id == user_id, AgentSession.external_session_id == external_id
                )
            )
        )
        .scalars()
        .all()
    )
    seen = {row.id for row in found}
    frontier = list(seen)
    for _ in range(MAX_DEPTH):
        if not frontier:
            break
        children = (
            (
                await session.execute(
                    select(AgentSession).where(
                        AgentSession.user_id == user_id, AgentSession.parent_session_id.in_(frontier)
                    )
                )
            )
            .scalars()
            .all()
        )
        frontier = [row.id for row in children if row.id not in seen]
        seen.update(frontier)
        found.extend(row for row in children if row.id in frontier)
    return found


async def unattended_created_issue(
    session: AsyncSession, user_id: int, external_id: str, *, unattended: bool
) -> int | None:
    """The one issue client session *external_id* of *user_id* created, when the rule above applies; else ``None``.

    *unattended* is what the usage says; a window started with platform
    ``cron`` makes the session unattended too.
    """
    windows = await session_windows(session, user_id, external_id)
    if not windows:
        return None
    ids = [row.id for row in windows]
    if any(row.issue_id is not None for row in windows):
        return None
    marked = await session.scalar(select(exists().where(AgentSessionMark.agent_session_id.in_(ids))))
    if marked:
        return None
    since = min(row.started_at for row in windows) - _AUDIT_SLACK
    in_session = (
        SecurityAuditLog.agent_session_id.in_(ids),
        SecurityAuditLog.user_id == user_id,
        SecurityAuditLog.created_at >= since,
    )
    refs = (
        (
            await session.execute(
                select(SecurityAuditLog.details["issue_ref"].astext)
                .where(*in_session, SecurityAuditLog.event_type == AuditEvent.ISSUE_CREATED.value)
                .distinct()
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if len(refs) != 1 or not refs[0]:
        return None
    if not unattended:
        by_cron = await session.scalar(
            select(
                exists().where(
                    *in_session,
                    SecurityAuditLog.event_type == AuditEvent.AGENT_SESSION_STARTED.value,
                    SecurityAuditLog.details["platform"].astext == CRON_PLATFORM,
                )
            )
        )
        if not by_cron:
            return None
    return await _issue_id(session, user_id, refs[0])


async def _issue_id(session: AsyncSession, user_id: int, ref: str) -> int | None:
    """The id of issue *ref* as *user_id* sees it now, else ``None``."""
    from specivo.services.issue_service import IssueService

    user = await session.get(User, user_id)
    if user is None:
        return None
    try:
        issue = await IssueService().get_by_display_key(session, ref, user)
    except AppError:
        return None
    return issue.id


# -- entries stored before the rule ------------------------------------------------------------


@dataclass
class BackfillCounts:
    """What a backfill run looked at and did."""

    candidates: int = 0
    attributed: int = 0
    skipped: int = 0


def _candidates(since: date | None) -> Select[int]:
    stmt = (
        select(AiUsageEntry.id)
        .where(
            AiUsageEntry.source == "reporter",
            AiUsageEntry.unattended.is_(True),
            AiUsageEntry.issue_id.is_(None),
            AiUsageEntry.project_id.is_not(None),
            AiUsageEntry.attribution_method != MANUAL_ATTRIBUTION,
            AiUsageEntry.external_session_id.is_not(None),
        )
        .order_by(AiUsageEntry.id)
    )
    if since is not None:
        stmt = stmt.where(AiUsageEntry.usage_date >= since)
    return stmt


async def attribute_entry(session: AsyncSession, entry: AiUsageEntry) -> int | None:
    """Give stored *entry* the issue its unattended session created; return the issue id, or ``None``.

    Only an entry the ingest would refine on a replay is changed: a reporter
    entry with a project and no issue, not moved by a person, whose issue is
    in the entry's own project and where the reporting account may still log
    the usage on it in the entry user's name. The project, the billing and
    the totals stay; the issue and ``attribution_method`` (``mcp_session``)
    are set and ``revision`` goes up. The client session is rebuilt by the
    caller after the commit.
    """
    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.services.ai_usage_service import AiUsageService

    if (
        entry.issue_id is not None
        or entry.project_id is None
        or entry.attribution_method == MANUAL_ATTRIBUTION
        or not entry.external_session_id
    ):
        return None
    issue_id: int | None = None
    for user_id in dict.fromkeys((entry.reporter_user_id, entry.user_id)):
        issue_id = await unattended_created_issue(
            session, user_id, entry.external_session_id, unattended=entry.unattended
        )
        if issue_id is not None:
            break
    if issue_id is None:
        return None
    issue = await session.get(Issue, issue_id)
    if issue is None or issue.project_id != entry.project_id:
        return None
    actor = await session.get(User, entry.reporter_user_id)
    target = await session.get(User, entry.user_id)
    project = await session.get(Project, entry.project_id)
    if actor is None or target is None or project is None:
        return None
    try:
        await AiUsageService().require_can_log(session, actor, target, project, issue.id)
    except AppError:
        return None
    entry.issue_id = issue.id
    entry.attribution_method = METHOD
    entry.revision += 1
    await session.flush()
    return issue.id


async def backfill_unattended_entries(
    factory: async_sessionmaker[AsyncSession], *, apply: bool, since: date | None = None
) -> BackfillCounts:
    """Apply the rule to stored entries (see :func:`attribute_entry`); each entry in its own transaction.

    A dry run only counts. Applied entries' client sessions are rebuilt in
    the same transaction, so the issue's Agents tab lists the session. A
    second run finds nothing to change: an entry with an issue is no longer a
    candidate.
    """
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    counts = BackfillCounts()
    async with factory() as session:
        ids = list((await session.execute(_candidates(since))).scalars().all())
    counts.candidates = len(ids)
    for entry_id in ids:
        async with factory() as session:
            entry = await session.get(AiUsageEntry, entry_id)
            if entry is None:
                counts.skipped += 1
                continue
            issue_id = await attribute_entry(session, entry)
            if issue_id is None:
                counts.skipped += 1
                await session.rollback()
                continue
            counts.attributed += 1
            if not apply:
                await session.rollback()
                continue
            external_id = entry.external_session_id
            user_id = entry.user_id
            await session.commit()
            if external_id:
                await AgentWorkSessionService().rebuild(session, user_id, external_id)
                await session.commit()
    return counts


__all__ = [
    "BackfillCounts",
    "attribute_entry",
    "backfill_unattended_entries",
    "session_windows",
    "unattended_created_issue",
]
