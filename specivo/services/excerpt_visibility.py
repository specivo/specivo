"""Which excerpts of a meeting a reader may know of.

An excerpt is cited by passage links, decisions and action items. One whose
every use is hidden from the reader (a link to an issue or page they may not
see, a rule suggestion of a private issue's key, a decision in a project they
may not read) would tell them that hidden thing exists: such an excerpt is
left out of the list and answers 404 like a missing one. An excerpt nothing
cites yet, or with at least one use the reader may see, is shown.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.decision import Decision
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.passage_link import PassageLink
from specivo.services import decision_access
from specivo.services.passage_link_reads import visible_targets_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User


async def hidden_excerpt_ids(session: AsyncSession, meeting: Meeting, reader: User) -> set[int]:
    """The excerpts of *meeting* cited only by uses *reader* may not see (the reader may open the meeting)."""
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
    if not cited:
        return set()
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
