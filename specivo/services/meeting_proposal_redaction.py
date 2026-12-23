"""Meeting proposals and transcript redaction: words a redaction hid never come back through a proposal.

A proposal's ``quote`` is a literal excerpt of its cited passages, and its
text fields (a summary, a decision's title, statement and rationale, an
action item's text) may repeat what was said. So:

- **at the redaction** (``quote_copies.redact``, the one path REST, the web
  pages and MCP take), in the same transaction, every proposal of the
  meeting whose cited passages meet the *lineage* of the redacted passage
  (the number and every number a split or a merge joined to it,
  ``conversations.passage_lineage``) loses its quote and has its text fields
  replaced by the redaction placeholder, in ``payload`` and
  ``decided_payload`` alike (:func:`scrub`). Nothing of it is kept, so a
  later purge of the redaction leaves no copy behind here either; undoing
  the redaction does not bring the proposal's text back;
- **at every read** (:func:`masked_ids`), whatever path made the redaction,
  a proposal citing a passage in the lineage of any current redaction is
  shown with no quote and placeholder text (``redacted: true``).

The object an accepted proposal made (a decision, an action item) is not
changed: like a decision recorded from passages, it is listed by the
redaction's quote copies (``quote_copies.record_decision``, ``record_unknown``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.models.meeting_proposal import MeetingProposal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting

#: The payload fields that hold free text (what was said may be in them).
TEXT_FIELDS: frozenset[str] = frozenset({"text", "title", "statement", "rationale"})


def masked_payload(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """*payload* with every text field replaced by the redaction placeholder; None stays None."""
    if payload is None:
        return None
    return {
        name: conversations.REDACTED_PLACEHOLDER if name in TEXT_FIELDS and value else value
        for name, value in payload.items()
    }


def _cites(proposal: MeetingProposal, numbers: set[int]) -> bool:
    return bool(numbers.intersection(proposal.passage_numbers))


async def scrub(session: AsyncSession, meeting: Meeting, redacted: Iterable[int]) -> int:
    """Clear the quote and text of *meeting*'s proposals citing the lineage of *redacted*; how many changed."""
    conversation = await conversations.get(session, meeting.conversation_id)
    lineage = await conversations.passage_lineage(session, conversation, list(redacted))
    if not lineage:
        return 0
    rows = (
        await session.execute(
            select(MeetingProposal)
            .where(MeetingProposal.meeting_id == meeting.id, MeetingProposal.passage_numbers.overlap(sorted(lineage)))
            .with_for_update()
        )
    ).scalars()
    changed = 0
    for proposal in rows:
        proposal.quote = None
        proposal.payload = masked_payload(proposal.payload) or {}
        proposal.decided_payload = masked_payload(proposal.decided_payload)
        changed += 1
    if changed:
        await session.flush()
    return changed


async def masked_ids(session: AsyncSession, conversation_id: int, proposals: Sequence[MeetingProposal]) -> set[int]:
    """The ids of *proposals* (of one meeting) citing a passage in the lineage of a current redaction."""
    if not proposals:
        return set()
    conversation = await conversations.get(session, conversation_id)
    redacted = await conversations.redacted_numbers(session, conversation)
    if not redacted:
        return set()
    lineage = await conversations.passage_lineage(session, conversation, redacted)
    return {p.id for p in proposals if _cites(p, lineage)}
