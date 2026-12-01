"""The AI usage entries that belong to an agent session, as a viewer may read them.

An entry belongs to a session of its own user by the client's session id
only (``external_session_id``): the reporter and ``specivo_log_ai_usage``
send it with the usage. A session without a client session id has no
entries, and an entry without one belongs to no session (it stays on the AI
usage pages). Time overlap is not used: with parallel sessions and subagents
it attached usage to whichever window was open.

Several session rows can share a client session id (a client that reconnects
opens a new row with the same id); each of them shows the entries of that id.
Visibility is ``AiUsageService.visible_entries_clause_any``: the viewer sees
only the entries they may read anywhere, whatever the session.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from sqlalchemy import and_, false, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.money import Money
from specivo.models.agent_session import AgentSession
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.ai_usage_service import AiUsageService

_usage = AiUsageService()


class ClientSession(Protocol):
    """What names a client session: a connection window (``AgentSession``) or a read model row."""

    @property
    def user_id(self) -> int: ...

    @property
    def external_session_id(self) -> str | None: ...

    @property
    def started_at(self) -> datetime: ...

    @property
    def last_activity_at(self) -> datetime: ...


@dataclass
class SessionUsage:
    """The counted usage of one agent session: entries and marginal spend per currency."""

    entries: int = 0
    spend: list[Money] = field(default_factory=list)


def session_match() -> ColumnElement[bool]:
    """The join condition between ``AiUsageEntry`` and the ``AgentSession`` it belongs to (see module docstring)."""
    return and_(
        AiUsageEntry.user_id == AgentSession.user_id,
        AgentSession.external_session_id.is_not(None),
        AiUsageEntry.external_session_id == AgentSession.external_session_id,
    )


async def usage_by_session(
    session: AsyncSession, viewer: User, keys: Sequence[tuple[int, str]], project: Project | None = None
) -> dict[tuple[int, str], SessionUsage]:
    """The counted entries and marginal spend of each client session ``(user id, client session id)`` in *keys*.

    As *viewer* may read them; one grouped query for the whole page of
    sessions. With *project*, only the entries of that project, under its
    AI usage rules (the project's session list: the same entries its agent
    time counts, never one of an issue the reader cannot see). Excluded
    entries are left out, as in every total. Sessions without usage are
    missing from the map.
    """
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    conditions: list[ColumnElement[bool]] = [
        tuple_(AiUsageEntry.user_id, AiUsageEntry.external_session_id).in_(wanted),
        AiUsageEntry.excluded_at.is_(None),
    ]
    conditions += await _readable(session, viewer, project)
    rows = await session.execute(
        select(
            AiUsageEntry.user_id,
            AiUsageEntry.external_session_id,
            AiUsageEntry.marginal_currency,
            func.count(AiUsageEntry.id),
            func.sum(AiUsageEntry.marginal_amount),
        )
        .where(*conditions)
        .group_by(AiUsageEntry.user_id, AiUsageEntry.external_session_id, AiUsageEntry.marginal_currency)
        .order_by(AiUsageEntry.user_id, AiUsageEntry.external_session_id, AiUsageEntry.marginal_currency)
    )
    usage: dict[tuple[int, str], SessionUsage] = {}
    for user_id, external_id, currency, count, total in rows.all():
        found = usage.setdefault((user_id, str(external_id)), SessionUsage())
        found.entries += int(count)
        if currency is not None and total is not None:
            found.spend.append(Money(total, currency))
    return usage


async def _readable(session: AsyncSession, viewer: User, project: Project | None) -> list[ColumnElement[bool]]:
    """The entries *viewer* may read: of *project* under its AI usage rules, never of an issue they cannot see;
    without *project*, anywhere they may read them."""
    if project is None:
        visible = await _usage.visible_entries_clause_any(session, viewer)
        return [visible] if visible is not None else []
    from specivo.services.agent_work_session_reads import visible_issue_ids

    out: list[ColumnElement[bool]] = [AiUsageEntry.project_id == project.id]
    issues = await visible_issue_ids(session, viewer, project)
    if issues is not None:
        out.append(or_(AiUsageEntry.issue_id.is_(None), AiUsageEntry.issue_id.in_(issues)))
    rules = await _usage.visible_entries_clause(session, viewer, project)
    if rules is not None:
        out.append(rules)
    return out


def belongs_to(key: ClientSession) -> ColumnElement[bool]:
    """The entries of *key*'s client session: same user and client session id; none without an id."""
    if key.external_session_id is None:
        return false()
    return and_(AiUsageEntry.user_id == key.user_id, AiUsageEntry.external_session_id == key.external_session_id)


async def session_entries(
    session: AsyncSession,
    viewer: User,
    agent_session: ClientSession,
    offset: int = 0,
    limit: int = 50,
    project: Project | None = None,
    issue_id: int | None = None,
) -> tuple[list[AiUsageEntry], int]:
    """The entries of *agent_session*'s client session that *viewer* may read, newest day first.

    *agent_session* is a connection window or an agent sessions read model
    row: both name the client session by user and client session id. With
    *project*, only that project's entries, as its session page and list
    count them. With *issue_id*, only the entries on that issue (the caller
    checks the reader may see it). Returns ``(page, total)``. Excluded entries
    are listed too (the table marks them), as on the AI usage pages.
    """
    conditions: list[ColumnElement[bool]] = [belongs_to(agent_session), *await _readable(session, viewer, project)]
    if issue_id is not None:
        conditions.append(AiUsageEntry.issue_id == issue_id)
    total = await session.scalar(select(func.count()).select_from(AiUsageEntry).where(*conditions)) or 0
    rows = await session.execute(
        select(AiUsageEntry)
        .where(*conditions)
        .order_by(AiUsageEntry.usage_date.desc(), AiUsageEntry.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(rows.scalars().all()), int(total)
