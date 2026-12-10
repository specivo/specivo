"""A decision's page: the decision as the reader may see it, what it supersedes, its history, and the item blocks.

- **Supersedes / superseded by**: the numbers come from ``DecisionOut``; their
  titles are read here (same project, which the reader may read).
- **History** (:func:`history`): the audit events of the decision
  (``DECISION_CREATED`` / ``UPDATED`` / ``SUPERSEDED``), newest first, as
  sentences: what changed (field names, never text or the ids of link
  targets) and who did it, named only when the reader may see that user (else
  "someone"), with "on behalf of" or "(autonomous)" for an agent.
- **Item blocks** (:func:`item_block`): the decisions tied to an issue or a
  wiki page (``DecisionService.for_item``), for the "Decisions" block of those
  pages; empty for an anonymous reader.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.core.i18n import gettext as _
from specivo.models.decision import Decision
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import decision_access
from specivo.services.decision_pages import DecisionRow, row_of, rows_for
from specivo.services.decision_service import DecisionService
from specivo.services.decision_views import decisions_out
from specivo.services.entity_link_people import shows_people
from specivo.services.entity_link_types import decision_url
from specivo.services.issue_service import IssueService
from specivo.services.nameable_users import listable_by_viewers
from specivo.services.security_audit_service import AuditEvent
from specivo.services.wiki_link_keys import resolve_wiki_link_keys

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.services.entity_link_model import NodeKey

_decisions = DecisionService()

#: The most history rows a page shows.
HISTORY_MAX = 50
_EVENTS = (AuditEvent.DECISION_CREATED, AuditEvent.DECISION_UPDATED, AuditEvent.DECISION_SUPERSEDED)


@dataclass(frozen=True, slots=True)
class Neighbour:
    """Another decision of the project named on this one's page."""

    number: int
    title: str
    status: str
    url: str


@dataclass(frozen=True, slots=True)
class HistoryRow:
    at: datetime
    text: str
    who: str


def field_labels() -> dict[str, str]:
    return {
        "title": _("title"),
        "statement": _("statement"),
        "rationale": _("rationale"),
        "status": _("status"),
        "decided_on": _("date"),
        "needs_implementation": _("needs an implementing issue"),
        "deciders": _("deciders"),
        "source": _("where it was decided"),
        "links": _("links"),
    }


async def neighbours(session: AsyncSession, project: Project, numbers: list[int]) -> dict[int, Neighbour]:
    """The decisions *numbers* of *project*, by number (one query)."""
    if not numbers:
        return {}
    rows = await session.execute(
        select(Decision.number, Decision.title, Decision.status).where(
            Decision.project_id == project.id, Decision.number.in_(numbers)
        )
    )
    return {n: Neighbour(n, title, status, decision_url(project.key, n)) for n, title, status in rows}


async def _names(session: AsyncSession, reader: User, ids: set[int]) -> dict[int, str]:
    """The login of each of *ids* the reader, and the person an agent acts for, may list in the user directory."""
    listed = await listable_by_viewers(session, reader, ids)
    return {user_id: user.login for user_id, user in listed.items()}


def _event_text(event: str, details: dict[str, Any]) -> str:
    if event == AuditEvent.DECISION_CREATED:
        return _("Recorded the decision")
    if event == AuditEvent.DECISION_SUPERSEDED:
        return _("Marked it superseded by decision #%(by)s") % {"by": details.get("by", "?")}
    if details.get("changed") == ["links"]:
        return _("Removed a link") if details.get("removed") else _("Added a link")
    labels = field_labels()
    changed = [labels.get(str(name), str(name)) for name in details.get("changed") or ()]
    return _("Changed the %(fields)s") % {"fields": ", ".join(changed)} if changed else _("Changed the decision")


def _who(row: SecurityAuditLog, names: dict[int, str], hidden: str) -> str:
    """Who did it; *hidden* names a user the reader may not be shown ("a person", or "someone" when anonymous)."""
    someone = _("someone")
    actor = names.get(row.user_id, hidden) if row.user_id is not None else someone
    details = row.details or {}
    if details.get("autonomous"):
        return actor + " " + _("(autonomous)")
    person = details.get("on_behalf_of")
    if isinstance(person, int):
        return actor + " " + _("on behalf of %(name)s") % {"name": names.get(person, hidden)}
    return actor


async def history(session: AsyncSession, reader: User, decision: Decision) -> list[HistoryRow]:
    """The decision's audit events as sentences, newest first (see the module docstring)."""
    rows = await _audit_rows(session, decision)
    ids: set[int] = {r.user_id for r in rows if r.user_id is not None}
    ids |= {p for r in rows if isinstance(p := (r.details or {}).get("on_behalf_of"), int)}
    # The anonymous reader is shown no people (``shows_people``), as everywhere else on the page.
    people = shows_people(reader)
    names = await _names(session, reader, ids) if people else {}
    hidden = _("a person") if people else _("someone")
    return [HistoryRow(r.created_at, _event_text(r.event_type, r.details or {}), _who(r, names, hidden)) for r in rows]


async def _audit_rows(session: AsyncSession, decision: Decision) -> list[SecurityAuditLog]:
    return list(
        (
            await session.execute(
                select(SecurityAuditLog)
                .where(
                    SecurityAuditLog.resource_type == "decision",
                    SecurityAuditLog.resource_id == decision.id,
                    SecurityAuditLog.project_id == decision.project_id,
                    SecurityAuditLog.event_type.in_([str(e) for e in _EVENTS]),
                )
                .order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id.desc())
                .limit(HISTORY_MAX)
            )
        ).scalars()
    )


@dataclass(slots=True)
class DecisionPage:
    row: DecisionRow
    supersedes: list[Neighbour]
    superseded_by: Neighbour | None
    history: list[HistoryRow]
    known_issue_refs: set[str]
    wiki_link_keys: dict[str, str]


async def decision_page(session: AsyncSession, reader: User, project: Project, decision: Decision) -> DecisionPage:
    """Everything the decision's page shows *reader* (who may read the project's decisions)."""
    out = (await decisions_out(session, reader, [decision]))[0]
    wanted = [*out.supersedes, *([out.superseded_by] if out.superseded_by else [])]
    named = await neighbours(session, project, wanted)
    texts = (out.statement, out.rationale)
    return DecisionPage(
        row=row_of(out),
        supersedes=[named[n] for n in out.supersedes if n in named],
        superseded_by=named.get(out.superseded_by) if out.superseded_by else None,
        history=await history(session, reader, decision),
        known_issue_refs=await IssueService().resolve_known_issue_refs(session, reader, *texts),
        wiki_link_keys=await resolve_wiki_link_keys(session, reader, *texts),
    )


async def item_block(session: AsyncSession, reader: User, item: NodeKey) -> list[DecisionRow]:
    """The decisions tied to issue or page *item* (which the reader sees), for its "Decisions" block."""
    if reader.is_anonymous:
        return []
    decisions = await _decisions.for_item(session, reader, item)
    return await rows_for(session, reader, decisions)


async def can_record(session: AsyncSession, user: User, project: Project) -> bool:
    """Whether *user* sees the "Record decision" controls in *project*."""
    return not user.is_anonymous and await decision_access.can_manage(session, user, project.id)


async def item_context(session: AsyncSession, reader: User, project: Project, item: NodeKey) -> dict[str, Any]:
    """What an issue or wiki page needs for its "Decisions" block and its "Record decision" controls."""
    from specivo.services.decision_pages import status_labels

    return {
        "item_decisions": await item_block(session, reader, item),
        "decision_status_labels": status_labels(),
        "can_record_decision": await can_record(session, reader, project),
    }
