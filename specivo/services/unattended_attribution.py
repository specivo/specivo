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

Then that issue counts as the session's issue for the whole session, stored
with its own attribution method :data:`METHOD` (``mcp_created``), which a
later real mark replaces on a replay. With two created issues, any real mark,
or an attended (interactive) session, nothing changes: interactive sessions
often create follow-up issues they do not work on.

"The session" is the whole lineage of the windows that declare the client
session id: up to the top window through ``parent_session_id``, then every
window below it (a Hermes subagent's own window). It is one account's windows
and audit rows only: another account's never count, whatever ids they carry.
The issue is looked up as that account sees it now (a moved issue is found by
its old key); callers still check that the usage may be logged there, as for
every inferred issue.

The ingest uses it between the session id matches and the time overlap of
step 2, and :func:`backfill_unattended_entries` applies it to entries stored
before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import Select, exists, select

from specivo.core.exceptions import AppError
from specivo.core.sql_ids import id_in
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import AgentSessionMark
from specivo.models.ai_usage_entry import MANUAL_ATTRIBUTION, AiUsageEntry
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

#: How many generations of windows are followed up and down (as ``LINEAGE_MAX_DEPTH``).
MAX_DEPTH = 10
#: The receiver's ``platform`` of a scheduled run.
CRON_PLATFORM = "cron"
#: Audit rows are partitioned by time: read from a little before the session's first window.
_AUDIT_SLACK = timedelta(minutes=5)
#: The attribution method of an issue found here (``AI_USAGE_ATTRIBUTION_METHODS``).
METHOD = "mcp_created"
#: Marks the backfill's audit rows.
BACKFILL_SOURCE = "attribute_unattended_usage"


async def session_windows(session: AsyncSession, user_id: int, external_id: str) -> list[AgentSession]:
    """*user_id*'s windows of client session *external_id*: its lineage, from the top window down."""
    declared = list(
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
    if not declared:
        return []
    tops: dict[int, AgentSession] = {}
    for row in declared:
        current, seen = row, {row.id}
        for _ in range(MAX_DEPTH):
            parent_id = current.parent_session_id
            if parent_id is None or parent_id in seen:
                break
            parent = await session.get(AgentSession, parent_id)
            if parent is None or parent.user_id != user_id:
                break
            seen.add(parent.id)
            current = parent
        tops[current.id] = current
    found = list(tops.values())
    seen_ids = set(tops)
    frontier = list(seen_ids)
    for _ in range(MAX_DEPTH):
        if not frontier:
            break
        children = (
            (
                await session.execute(
                    select(AgentSession).where(
                        AgentSession.user_id == user_id, id_in(AgentSession.parent_session_id, frontier)
                    )
                )
            )
            .scalars()
            .all()
        )
        new = [row for row in children if row.id not in seen_ids]
        seen_ids.update(row.id for row in new)
        found.extend(new)
        frontier = [row.id for row in new]
    return found


async def created_issue_of(
    session: AsyncSession, user_id: int, windows: list[AgentSession], *, unattended: bool
) -> int | None:
    """The one issue *windows* (one client session of *user_id*) created, when the rule applies; else ``None``.

    *unattended* is what the usage says; a window started with platform
    ``cron`` makes the session unattended too. An attended session costs one
    audit query: whether it started from cron.
    """
    if not windows or any(row.issue_id is not None for row in windows):
        return None
    ids = [row.id for row in windows]
    since = min(row.started_at for row in windows) - _AUDIT_SLACK
    in_session = (
        id_in(SecurityAuditLog.agent_session_id, ids),
        SecurityAuditLog.user_id == user_id,
        SecurityAuditLog.created_at >= since,
    )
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
    if await session.scalar(select(exists().where(id_in(AgentSessionMark.agent_session_id, ids)))):
        return None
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
    return await _issue_id(session, user_id, refs[0])


async def unattended_created_issue(
    session: AsyncSession, user_ids: list[int], external_id: str, *, unattended: bool
) -> int | None:
    """The issue client session *external_id* created under the rule, judged on the first of *user_ids* that has
    windows with that id (the reporting account, then the target); ``None`` when the rule does not apply.

    One account decides: when the reporting account has windows of the session, the target's are never read,
    so two accounts' partial views are never mixed.
    """
    for user_id in user_ids:
        windows = await session_windows(session, user_id, external_id)
        if windows:
            return await created_issue_of(session, user_id, windows, unattended=unattended)
    return None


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
    failed: int = 0


def _candidates(since: date | None) -> Select[int]:
    # Not filtered on ``unattended``: a run the receiver saw start from cron counts too.
    stmt = (
        select(AiUsageEntry.id)
        .where(
            AiUsageEntry.source == "reporter",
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
    the totals stay; the issue and ``attribution_method`` (:data:`METHOD`)
    are set, ``revision`` goes up and an ``ai_usage_updated_by_other`` audit
    row (no acting account, ``source`` :data:`BACKFILL_SOURCE`) records it.
    *entry* should be read ``FOR UPDATE``.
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
    users = list(dict.fromkeys((entry.reporter_user_id, entry.user_id)))
    issue_id = await unattended_created_issue(session, users, entry.external_session_id, unattended=entry.unattended)
    if issue_id is None:
        return None
    issue = await session.get(Issue, issue_id)
    if issue is None or issue.project_id != entry.project_id:
        return None
    actor = await session.get(User, entry.reporter_user_id)
    target = await session.get(User, entry.user_id)
    project = await session.get(Project, entry.project_id)
    if actor is None or target is None or project is None or actor.status != "active":
        return None
    try:
        # Under the account's own principal, so an agent's person is checked too (this runs from a command).
        with acting_principal.as_account(actor):
            await AiUsageService().require_can_log(session, actor, target, project, issue.id, audit=False)
    except AppError:
        return None
    entry.issue_id = issue.id
    entry.attribution_method = METHOD
    entry.revision += 1
    await session.flush()
    await SecurityAuditService().log_ai_usage_change(
        session,
        AuditEvent.AI_USAGE_UPDATED_BY_OTHER,
        user_id=None,
        details={
            "source": BACKFILL_SOURCE,
            "issue_ref": issue.display_key,
            "attribution_method": METHOD,
            "revision": entry.revision,
        },
        resource_id=entry.id,
        project_id=entry.project_id,
    )
    return issue.id


async def backfill_unattended_entries(
    factory: async_sessionmaker[AsyncSession], *, apply: bool, since: date | None = None
) -> BackfillCounts:
    """Apply the rule to stored entries (see :func:`attribute_entry`); each entry in its own transaction.

    A dry run only counts and writes nothing. With *apply*, the entry change
    and the rebuild of its client session commit together, so the issue's
    Agents tab lists the session; an entry whose rebuild fails is rolled back
    whole, counted as failed and stays a candidate for the next run. A second
    run finds nothing to change: an entry with an issue is no longer a
    candidate.
    """
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    counts = BackfillCounts()
    async with factory() as session:
        ids = list((await session.execute(_candidates(since))).scalars().all())
    counts.candidates = len(ids)
    for entry_id in ids:
        async with factory() as session:
            try:
                entry = await session.get(AiUsageEntry, entry_id, with_for_update=True)
                issue_id = await attribute_entry(session, entry) if entry is not None else None
                if entry is None or issue_id is None:
                    counts.skipped += 1
                    await session.rollback()
                    continue
                if not apply:
                    counts.attributed += 1
                    await session.rollback()
                    continue
                await AgentWorkSessionService().rebuild(session, entry.user_id, str(entry.external_session_id))
                await session.commit()
            except Exception as exc:
                await session.rollback()
                counts.failed += 1
                # The error's type only: a database error's text can quote the statement and its ids.
                logger.warning("AI usage entry %s left as it was: %s", entry_id, type(exc).__name__)
                logger.debug("Details", exc_info=True)
                continue
            counts.attributed += 1
    return counts


__all__ = [
    "METHOD",
    "BackfillCounts",
    "attribute_entry",
    "backfill_unattended_entries",
    "created_issue_of",
    "session_windows",
    "unattended_created_issue",
]
