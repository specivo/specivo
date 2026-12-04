"""The audit of held passage links to dead targets that a passage delete or a transcript replace removes.

A held link whose target is dead (a wiki page in the trash, an item of a
project whose module is off; ``passage_link_guards.dead_held``) blocks
nothing, so a passage delete and a replace import, plain or forced, remove it
with the passages although nobody could unlink it by hand. Dead is often
temporary (the page is restored, the module switched back on), so the hooks
that remove links (``PassageLinkHooks.on_delete`` and ``on_clear``) collect
those links first, in the same transaction, and write one security audit
row, ``meeting_passage_links_dropped``, per meeting: the meeting's number,
the ``trigger`` (``delete`` or ``replace``), each link's id with its
target's kind, id and project, and the principal (``on_behalf_of`` or
``autonomous`` for an agent). Nothing removed, nothing written.

The row goes to the security audit log only, which administrators read. It
names no agent session (no agent session timeline lists it), and it is not
in the passage revision: meeting readers see those, and the entries would
tell them that hidden or dead targets exist.

The links are collected only once the delete or the replace is allowed: the
refusal checks stay one statement of a fixed shape (``passage_link_guards``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.meeting_link_service import target_of
from specivo.services.passage_link_guards import dead_held
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: The most links one row lists; a larger removal writes more rows.
LINKS_PER_ROW = 200

_audit = SecurityAuditService()


@dataclass(frozen=True, slots=True)
class DroppedLink:
    """A held link to a dead target, about to be removed."""

    id: int
    conversation_id: int
    kind: str
    target_id: int
    project_id: int | None

    def entry(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "target_id": self.target_id, "project_id": self.project_id}


async def dead_links(session: AsyncSession, scope: ColumnElement[bool]) -> list[DroppedLink]:
    """The held links to dead targets among *scope*, with their targets' projects; one statement."""
    rows = await session.execute(
        select(
            PassageLink.id,
            PassageLink.conversation_id,
            PassageLink.target_issue_id,
            PassageLink.target_wiki_page_id,
            func.coalesce(Issue.project_id, Wiki.project_id).label("project_id"),
        )
        .outerjoin(Issue, Issue.id == PassageLink.target_issue_id)
        .outerjoin(WikiPage, WikiPage.id == PassageLink.target_wiki_page_id)
        .outerjoin(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(scope, dead_held())
        .order_by(PassageLink.id)
    )
    dropped = []
    for row in rows.all():
        kind, target_id = target_of(row)
        project_id = row.project_id
        dropped.append(
            DroppedLink(
                id=row.id,
                conversation_id=row.conversation_id,
                kind=kind,
                target_id=target_id,
                project_id=int(project_id) if project_id is not None else None,
            )
        )
    return dropped


async def audit_dropped(session: AsyncSession, actor: User, links: Sequence[DroppedLink], trigger: str) -> None:
    """Write ``meeting_passage_links_dropped`` for *links*, removed by *actor*; nothing when there are none."""
    if not links:
        return
    from specivo.services.meeting_service import principal_details

    conversation_ids = sorted({dropped.conversation_id for dropped in links})
    meetings = {
        row.conversation_id: row
        for row in (
            await session.execute(
                select(Meeting.id, Meeting.number, Meeting.project_id, Meeting.conversation_id).where(
                    Meeting.conversation_id.in_(conversation_ids)
                )
            )
        ).all()
    }
    principal = principal_details(actor)
    for conversation_id in conversation_ids:
        meeting = meetings.get(conversation_id)
        columns: dict[str, Any] = (
            {"resource_type": "meeting", "resource_id": meeting.id, "project_id": meeting.project_id}
            if meeting is not None
            else {}
        )
        mine = [dropped.entry() for dropped in links if dropped.conversation_id == conversation_id]
        for part in batched(mine, LINKS_PER_ROW, strict=False):
            details = {
                "number": meeting.number if meeting is not None else None,
                "conversation_id": conversation_id,
                "trigger": trigger,
                "links": list(part),
                **principal,
            }
            await _audit.log_event(
                session, AuditEvent.MEETING_PASSAGE_LINKS_DROPPED, user_id=actor.id, details=details, **columns
            )
