"""The audit of held passage links to dead targets that a passage delete or a transcript replace removes.

A held link whose target is dead (a wiki page in the trash, an item of a
project whose module is off; ``passage_link_guards.dead_held``) blocks
nothing, so a passage delete and a replace import, plain or forced, remove it
with the passages although nobody could unlink it by hand. Dead is often
temporary (the page is restored, the module switched back on), so the hooks
that remove links (``PassageLinkHooks.on_delete`` and ``on_clear``) delete
them through :func:`delete_links`, which tells the dead ones in the same
statement, and write in the same transaction one security audit row,
``meeting_passage_links_dropped``, per meeting (one more per
:data:`LINKS_PER_ROW` links): the meeting's number, its ``conversation_id``,
the ``trigger`` (``delete`` or ``replace``), each link's id with its
target's kind, id and project, and the principal (``on_behalf_of`` or
``autonomous`` for an agent). Nothing removed, nothing written.

The row fails closed, unlike most audit writes (ADR 0004 §18): it is the
only record of a link nobody can make again from the passage, so a failed
write fails the delete or the replace with it.

The row goes to the security audit log only, which administrators read. It
names no agent session (no agent session timeline lists it), and it is not
in the passage revision: meeting readers see those, and the entries would
tell them that hidden or dead targets exist.

:func:`audit_rule_links_added` writes ``meeting_passage_rule_links_added``:
the links the issue-key rule made to issues of other projects than the
meeting's, on the rights of the person or agent whose change queued the run
(``passage_link_rules``), one row per meeting and scan batch of a run
(500 passages; one more per :data:`LINKS_PER_ROW` links). It names only links that were made: a key the
actor could not link is never named anywhere.

The links are told apart only once the delete or the replace is allowed:
the refusal checks stay one statement of a fixed shape (``passage_link_guards``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any

from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE
from specivo.services.meeting_link_service import target_of
from specivo.services.passage_link_guards import dead_held
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: The most links one row lists; a larger removal writes more rows.
LINKS_PER_ROW = 200

_audit = SecurityAuditService()


@dataclass(frozen=True, slots=True)
class DroppedLink:
    """A held link to a dead target that was removed."""

    id: int
    conversation_id: int
    kind: str
    target_id: int
    project_id: int

    def entry(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "target_id": self.target_id, "project_id": self.project_id}


async def delete_links(session: AsyncSession, scope: ColumnElement[bool]) -> list[DroppedLink]:
    """Delete the links of *scope*; the held ones whose target was dead, with their targets' projects.

    Whether a target is dead is decided by the delete statement itself
    (``RETURNING``), so a page restored or a module switched back on while
    the links go cannot slip a link between a check and the delete. The
    targets' projects are read afterwards, only when a dead link went (they
    do not change with the target's state).
    """
    rows = (
        await session.execute(
            delete(PassageLink)
            .where(scope)
            .returning(
                PassageLink.id,
                PassageLink.conversation_id,
                PassageLink.target_issue_id,
                PassageLink.target_wiki_page_id,
                dead_held().label("dead"),
            )
            .execution_options(synchronize_session=False)
        )
    ).all()
    dead = sorted((row for row in rows if row.dead), key=lambda row: row.id)
    if not dead:
        return []
    projects = await _projects(session, [target_of(row) for row in dead])
    return [
        DroppedLink(
            id=row.id,
            conversation_id=row.conversation_id,
            kind=target_of(row)[0],
            target_id=target_of(row)[1],
            project_id=projects[target_of(row)],
        )
        for row in dead
    ]


async def _projects(session: AsyncSession, targets: list[tuple[str, int]]) -> dict[tuple[str, int], int]:
    """The project of each target (it exists: links to a deleted item are gone with it); one statement per kind."""
    out: dict[tuple[str, int], int] = {}
    issue_ids = sorted({target_id for kind, target_id in targets if kind == ISSUE})
    if issue_ids:
        rows = await session.execute(select(Issue.id, Issue.project_id).where(id_in(Issue.id, issue_ids)))
        out.update({(ISSUE, int(iid)): int(pid) for iid, pid in rows.all()})
    page_ids = sorted({target_id for kind, target_id in targets if kind == WIKI_PAGE})
    if page_ids:
        rows = await session.execute(
            select(WikiPage.id, Wiki.project_id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(id_in(WikiPage.id, page_ids))
        )
        out.update({(WIKI_PAGE, int(pid_)): int(project) for pid_, project in rows.all()})
    return out


async def _meeting_columns(session: AsyncSession, conversation_ids: list[int]) -> dict[int, Any]:
    """The meeting row (id, number, project) of each conversation of *conversation_ids* that has one."""
    return {
        row.conversation_id: row
        for row in (
            await session.execute(
                select(Meeting.id, Meeting.number, Meeting.project_id, Meeting.conversation_id).where(
                    id_in(Meeting.conversation_id, conversation_ids)
                )
            )
        ).all()
    }


def _resource(meeting: Any) -> dict[str, Any]:
    if meeting is None:
        return {}
    return {"resource_type": "meeting", "resource_id": meeting.id, "project_id": meeting.project_id}


async def audit_rule_links_added(
    session: AsyncSession, actor: User, conversation_id: int, links: Sequence[tuple[int, int, int]]
) -> None:
    """Write ``meeting_passage_rule_links_added`` for *links* (``(link id, issue id, project id)``) made for *actor*.

    Run under the actor's principal (``passage_link_actor.BoundActor.bound``),
    so the row says on whose behalf. Nothing when there are none.
    """
    if not links:
        return
    from specivo.services.meeting_service import principal_details

    meeting = (await _meeting_columns(session, [conversation_id])).get(conversation_id)
    entries = [
        {"id": link_id, "issue_id": issue_id, "project_id": project_id} for link_id, issue_id, project_id in links
    ]
    for part in batched(entries, LINKS_PER_ROW, strict=False):
        details = {
            "number": meeting.number if meeting is not None else None,
            "conversation_id": conversation_id,
            "links": list(part),
            **principal_details(actor),
        }
        await _audit.log_event(
            session,
            AuditEvent.MEETING_PASSAGE_RULE_LINKS_ADDED,
            user_id=actor.id,
            details=details,
            **_resource(meeting),
        )


async def audit_dropped(session: AsyncSession, actor: User | None, links: Sequence[DroppedLink], trigger: str) -> None:
    """Write ``meeting_passage_links_dropped`` for *links*, removed by *actor* (None: retention), if there are any."""
    if not links:
        return
    from specivo.services.meeting_service import principal_details

    conversation_ids = sorted({dropped.conversation_id for dropped in links})
    meetings = await _meeting_columns(session, conversation_ids)
    principal = principal_details(actor) if actor is not None else {"autonomous": True}
    user_id = actor.id if actor is not None else None
    for conversation_id in conversation_ids:
        meeting = meetings.get(conversation_id)
        columns = _resource(meeting)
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
                session, AuditEvent.MEETING_PASSAGE_LINKS_DROPPED, user_id=user_id, details=details, **columns
            )
