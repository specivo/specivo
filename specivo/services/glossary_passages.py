"""Glossary mentions in meeting transcripts: a curated term said in a passage links the passage to its concept.

The same rule as for issues and pages (``glossary_matcher``: boundaries,
case, the longest term, scripts without spaces) and the same stored shape
(``glossary_matching.reconcile``: origin ``rule``, detail ``glossary``, a
rejected mention never comes back), over the text of each passage
(``passages.text``, with the redaction placeholder where something was
hidden). A mention names the passage and its meeting
(``concept_mentions.source_passage_id``, ``source_meeting_id``); only the
meeting's own project's terms are matched.

When it runs:

- after a transcript import or a review change, with the issue-key rule
  (``passage_link_rules.link_conversation``, task ``link_passages``): over the
  whole transcript after an import, over the changed passages after an edit;
- when the glossary changes (``glossary_rematch``): every meeting of the
  project (:func:`match_project_meetings`), each under the meeting's and the
  transcript's row locks, as the rule task and every transcript edit take them.

Every match takes the project's glossary lock (``concept_store.lock_project``)
after the meeting's row locks and before it reads the terms or any mention, so
a merge cannot delete a concept between the two.

A passage that goes (deleted, merged away, the transcript replaced) loses
its mentions at once, and a redacted passage too until the rule runs again
(``meeting_outcome_hooks``), so a mention never keeps an excerpt of hidden
words. Who may read a passage's mention is the meeting's read rule
(``entity_link_concepts``).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.exceptions import NotFoundError
from specivo.models.concept import SOURCE_PASSAGE, ConceptMention, EntityConcept
from specivo.models.meeting import Meeting
from specivo.models.provenance import ORIGIN_RULE
from specivo.services.concept_store import lock_project
from specivo.services.glossary_matcher import hits_by_concept
from specivo.services.glossary_matching import Hits, MatchSummary, compiled_terms, reconcile

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: Passages read per batch.
BATCH_SIZE = 500


async def _existing(
    session: AsyncSession, project_id: int, meeting_id: int, passage_ids: Sequence[uuid.UUID]
) -> list[ConceptMention]:
    """The mentions of *passage_ids* of the meeting by concepts of *project_id* (any origin), to be reconciled."""
    rows = await session.execute(
        select(ConceptMention)
        .join(EntityConcept, EntityConcept.id == ConceptMention.concept_id)
        .where(
            EntityConcept.project_id == project_id,
            ConceptMention.source_meeting_id == meeting_id,
            ConceptMention.source_passage_id.in_(list(passage_ids)),
        )
        .order_by(ConceptMention.id)
    )
    return list(rows.scalars())


async def match_meeting(
    session: AsyncSession, meeting: Meeting, passage_ids: Sequence[uuid.UUID] | None = None
) -> MatchSummary:
    """Match the meeting's passages (*passage_ids* only, when given) against its project's terms; flushes.

    The caller holds the meeting's and its transcript's row locks (as every
    transcript writer does), so no edit, redaction or delete lands between
    reading a passage and storing its mentions. The project's glossary lock is
    taken next, before the terms are read.
    """
    await lock_project(session, meeting.project_id)
    compiled = await compiled_terms(session, meeting.project_id)
    summary = MatchSummary()
    last = uuid.UUID(int=0)
    while True:
        batch = await conversations.scan_texts(
            session, meeting.conversation_id, conversations.KIND_MEETING, after=last, limit=BATCH_SIZE, ids=passage_ids
        )
        if not batch:
            return summary
        ids = [passage_id for passage_id, _number, _text in batch]
        existing = await _existing(session, meeting.project_id, meeting.id, ids)
        if not compiled.empty or any(row.origin == ORIGIN_RULE for row in existing):
            hits: Hits = (
                {}
                if compiled.empty
                else {(SOURCE_PASSAGE, pid): hits_by_concept(text, compiled) for pid, _number, text in batch}
            )
            part = await reconcile(session, existing, hits, {"source_meeting_id": meeting.id})
            summary.add(part)
        summary.sources += len(batch)
        last = batch[-1][0]


async def match_conversation(
    session: AsyncSession, conversation_id: int, passage_ids: Sequence[uuid.UUID] | None = None
) -> MatchSummary:
    """:func:`match_meeting` for the meeting whose transcript is *conversation_id*; nothing for any other owner."""
    meeting = await session.scalar(select(Meeting).where(Meeting.conversation_id == conversation_id))
    if meeting is None:
        return MatchSummary()
    return await match_meeting(session, meeting, passage_ids)


async def _locked_meeting(session: AsyncSession, meeting_id: int) -> Meeting | None:
    """The meeting, with its own and its transcript's row locks (the order every writer takes); None once gone."""
    meeting = await session.get(Meeting, meeting_id)
    if meeting is None:
        return None
    try:
        conversation = await conversations.get(session, meeting.conversation_id)
        await conversations.policy_for(conversation.kind).lock_owner(session, conversation)
        await conversations.lock(session, conversation)
    except NotFoundError:
        return None
    # Read again under the lock: the meeting may have been deleted while we waited.
    return await session.scalar(
        select(Meeting).where(Meeting.id == meeting_id).execution_options(populate_existing=True)
    )


async def match_project_meetings(session: AsyncSession, project_id: int) -> MatchSummary:
    """Match every meeting of *project_id* again, each under its locks and committed on its own (a glossary change)."""
    summary = MatchSummary()
    ids = list(await session.scalars(select(Meeting.id).where(Meeting.project_id == project_id).order_by(Meeting.id)))
    for meeting_id in ids:
        meeting = await _locked_meeting(session, meeting_id)
        if meeting is not None:
            summary.add(await match_meeting(session, meeting))
        await session.commit()
    return summary
