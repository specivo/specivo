"""Which excerpts of a meeting a reader may know of.

An excerpt is cited by passage links, decisions and action items. One whose
every use is hidden from the reader (a link to an issue or page they may not
see, a rule suggestion of a private issue's key, a decision in a project they
may not read) would tell them that hidden thing exists: such an excerpt is
left out of the list and answers 404 like a missing one. An excerpt nothing
cites yet, or with at least one use the reader may see, is shown.

An agent working for a person may know of an excerpt only when both may
(``acting_principal.read_binding``): what is hidden from either is hidden.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.decision import Decision
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.passage_link import PassageLink
from specivo.services import acting_principal, decision_access
from specivo.services.passage_link_reads import visible_targets_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User


async def hidden_excerpt_ids(session: AsyncSession, meeting: Meeting, reader: User) -> set[int]:
    """The excerpts of *meeting* cited only by uses *reader* may not see (the reader may open the meeting).

    For an agent working for a person, also those cited only by uses the person may not see.
    """
    hidden = await _hidden_for(session, meeting, reader)
    binding = await acting_principal.read_binding(session, reader)
    if binding is None:
        return hidden
    if binding.person is None:
        return hidden | await _hidden_for(session, meeting, None)
    return hidden | await _hidden_for(session, meeting, binding.person)


async def _hidden_for(session: AsyncSession, meeting: Meeting, reader: User | None) -> set[int]:
    """:func:`hidden_excerpt_ids` for *reader* alone; None sees no use, so every cited excerpt is hidden."""
    conversation_id = meeting.conversation_id
    linked = set(
        (
            await session.execute(
                select(PassageLink.excerpt_id).where(PassageLink.conversation_id == conversation_id).distinct()
            )
        ).scalars()
    )
    decided = {
        int(excerpt_id or 0): int(project_id)
        for excerpt_id, project_id in (
            await session.execute(
                select(Decision.source_excerpt_id, Decision.project_id).where(
                    Decision.source_meeting_id == meeting.id, Decision.source_excerpt_id.is_not(None)
                )
            )
        ).all()
    }
    cited = linked | set(decided)
    if not cited or reader is None:
        return cited
    seen = set(
        (
            await session.execute(
                select(PassageLink.excerpt_id)
                .where(
                    PassageLink.conversation_id == conversation_id,
                    await visible_targets_clause(session, reader, conversation_id),
                )
                .distinct()
            )
        ).scalars()
    )
    readable = await decision_access.readable_among(session, reader, set(decided.values()))
    seen |= {excerpt_id for excerpt_id, project_id in decided.items() if project_id in readable}
    # Action items belong to the meeting itself: whoever may open it sees them.
    seen |= {
        int(excerpt_id or 0)
        for excerpt_id in (
            await session.execute(
                select(MeetingActionItem.excerpt_id).where(
                    MeetingActionItem.meeting_id == meeting.id, MeetingActionItem.excerpt_id.is_not(None)
                )
            )
        ).scalars()
    }
    return cited - seen
