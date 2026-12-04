"""The conversations orphan sweep, audited: what ``conversations.api.sweep_orphans`` found, as audit events.

The sweep itself (:mod:`specivo.conversations.services.orphan_sweep`) finds
and repairs; this module writes each finding as one audit event in the same
transaction (no actor: a task did it), so a repair and its record commit
together. Event ``conversation_access_repaired`` for a repaired access,
``conversation_orphan_found`` for the rest; ``details`` carry the finding,
the conversation's id and kind, and ids, never text.

Passage links get the same treatment (:func:`sweep_passage_links`). No
foreign key ties a link to its passages, which live in schema ``conv`` (the
boundary allows none; a composite key into the partitioned passages would
also need their partition keys). Every write path keeps a link's
``conversation_id`` and its passages in step, and every read joins a link to
its passages on the id *and* the conversation, so a link that drifted shows
nothing of another meeting. The sweep makes such drift visible: a link whose
start or end passage is gone (``passage_link_passage_gone``) or belongs to
another conversation (``passage_link_conversation_mismatch``) is reported as
``conversation_orphan_found`` with ``resource_type`` ``passage_link``.
Reported, not removed, like the other orphans.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

_audit = SecurityAuditService()

#: Conversations checked per transaction when the sweep commits as it goes (the task).
BATCH = 100
#: Passage links checked per pair of statements (the links, then their passages' conversations).
LINK_BATCH = 500

PASSAGE_GONE = "passage_link_passage_gone"
CONVERSATION_MISMATCH = "passage_link_conversation_mismatch"


@dataclass(frozen=True, slots=True)
class _Link:
    id: int
    conversation_id: int
    passage_id: uuid.UUID
    end_passage_id: uuid.UUID | None


async def sweep_and_audit(session: AsyncSession, *, commit: bool = False, batch: int = BATCH) -> int:
    """Run the sweep and audit every finding; how many there were.

    With *commit*, each batch's repairs and audit rows commit together before
    the next batch, so a repair's row locks are held for one batch, and the
    session forgets the batch's rows.
    """
    total, after = 0, 0
    while True:
        findings, last = await conversations.sweep_orphans_batch(session, after=after, limit=batch)
        for finding in findings:
            await _log(session, finding)
        total += len(findings)
        if commit:
            await session.commit()
            session.expunge_all()
        if last is None:
            return total + await sweep_passage_links(session, commit=commit)
        after = last


async def sweep_passage_links(session: AsyncSession, *, commit: bool = False, batch: int = LINK_BATCH) -> int:
    """Report the passage links whose passages are gone or in another conversation; how many were found.

    Two statements a batch, never a join across the schemas: the links by id,
    then the conversations of their passages (``conversations.passage_homes``).
    """
    total, after = 0, 0
    while links := await _links_after(session, after, batch):
        total += await _report_links(session, links)
        if commit:
            await session.commit()
        after = links[-1].id
    return total


async def _links_after(session: AsyncSession, after: int, limit: int) -> list[_Link]:
    """The next *limit* links by id after *after*: ids and passage ids only."""
    rows = await session.execute(
        select(PassageLink.id, PassageLink.conversation_id, PassageLink.passage_id, PassageLink.end_passage_id)
        .where(PassageLink.id > after)
        .order_by(PassageLink.id)
        .limit(limit)
    )
    return [_Link(*row) for row in rows.all()]


async def _report_links(session: AsyncSession, links: list[_Link]) -> int:
    """Audit each drifted end of *links*; how many were found."""
    homes = await conversations.passage_homes(
        session, {pid for link in links for pid in (link.passage_id, link.end_passage_id) if pid is not None}
    )
    found = [(link, finding, end) for link in links for finding, end in _link_findings(link, homes)]
    if found:
        projects = await _meeting_projects(session, {link.conversation_id for link, _f, _e in found})
        for link, finding, end in found:
            await _log_link(session, link, finding, end, projects.get(link.conversation_id))
    return len(found)


def _link_findings(link: _Link, homes: dict[uuid.UUID, int]) -> list[tuple[str, bool]]:
    """``(finding, on the end passage)`` for each end of *link* whose passage is gone or elsewhere."""
    out: list[tuple[str, bool]] = []
    for passage_id, end in ((link.passage_id, False), (link.end_passage_id, True)):
        if passage_id is None:
            continue
        home = homes.get(passage_id)
        if home is None:
            out.append((PASSAGE_GONE, end))
        elif home != link.conversation_id:
            out.append((CONVERSATION_MISMATCH, end))
    return out


async def _meeting_projects(session: AsyncSession, conversation_ids: set[int]) -> dict[int, int]:
    """The project of each conversation's meeting, by conversation id."""
    rows = await session.execute(
        select(Meeting.conversation_id, Meeting.project_id).where(Meeting.conversation_id.in_(conversation_ids))
    )
    return {int(cid): int(pid) for cid, pid in rows.all() if cid is not None}


async def _log_link(session: AsyncSession, link: _Link, finding: str, end: bool, project_id: int | None) -> None:
    await _audit.log_event(
        session,
        AuditEvent.CONVERSATION_ORPHAN_FOUND,
        resource_type="passage_link",
        resource_id=link.id,
        project_id=project_id,
        details={"finding": finding, "conversation_id": link.conversation_id, "end_passage": end},
    )


async def _log(session: AsyncSession, finding: conversations.Finding) -> None:
    event = (
        AuditEvent.CONVERSATION_ACCESS_REPAIRED
        if finding.finding == conversations.FINDING_ACCESS_REPAIRED
        else AuditEvent.CONVERSATION_ORPHAN_FOUND
    )
    await _audit.log_event(
        session,
        event,
        resource_type="conversation",
        resource_id=finding.conversation_id,
        # A gone project has no row to name; the id stays in the details.
        project_id=None if finding.finding == conversations.FINDING_PROJECT_GONE else finding.project_id,
        details={
            "finding": finding.finding,
            "kind": finding.kind,
            "conversation_project_id": finding.project_id,
            **finding.details,
        },
    )
