"""The copies of an erased person's words outside the transcript: issues, decisions and what is derived from them.

``quote_copies`` records which issues and decisions were made from passages.
For those, and for the meeting itself, :func:`replace` puts ``[erased]`` where
the words stand (:mod:`~specivo.services.erased_words`): in an issue its
subject, description, comments and the history of all of them; in a decision
its title, statement and rationale; in a meeting its agenda, notes, summary
and action items. The proposals citing the passages are cleared as after a
redaction (``meeting_proposal_redaction``).

What repeats an issue's text goes in the same transaction: its search text
with keywords and vectors, the labels of its links, the glossary's excerpts,
and the stored bodies of its webhook deliveries. Notifications name an issue
by id and hold no text. What was already sent (e-mail, webhooks, a mirror) is
out of reach.

No history entry is written and nobody is notified: the text itself says what
happened to it. Every item is reported, ``replaced`` or, when none of the
words were found in it, ``check``: it may repeat them in other words.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy import delete, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.concept import ConceptExtractionSource, ConceptMention
from specivo.models.decision import Decision
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.search import SearchSource
from specivo.models.webhook import WebhookDelivery
from specivo.services import meeting_proposal_redaction, quote_copies
from specivo.services.entity_link_types import DECISION, ISSUE
from specivo.services.erased_words import ErasedWords
from specivo.services.search_index_service import sync_sources

REPLACED = "replaced"
CHECK = "check"
MEETING = "meeting"

type Items = dict[str, str]


async def replace(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Collection[int], words: ErasedWords
) -> Items:
    """Replace the copies of passages *numbers*; what was looked at (``issue:12``) and what became of it.

    Called before the passages are purged, under the conversation's lock,
    which making a copy takes too: no copy made meanwhile is missed.
    """
    items: Items = {}
    for kind, item_id in sorted(await quote_copies.targets_of(session, conversation, numbers)):
        change = _in_issue if kind == ISSUE else _in_decision
        items[f"{kind}:{item_id}"] = REPLACED if await change(session, item_id, words) else CHECK
    if conversation.kind == conversations.KIND_MEETING:
        items |= await _in_meeting(session, conversation, numbers, words)
    return items


def _clean(row: Any, names: Collection[str], words: ErasedWords) -> bool:
    """Clean the text columns *names* of *row*; whether one changed."""
    changed = False
    for name in names:
        old = getattr(row, name)
        new = words.clean(old)
        if new != old:
            setattr(row, name, new)
            changed = True
    return changed


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


async def _in_issue(session: AsyncSession, issue_id: int, words: ErasedWords) -> bool:
    issue = await session.scalar(
        select(Issue).where(Issue.id == issue_id).with_for_update(of=Issue).execution_options(populate_existing=True)
    )
    if issue is None:  # pragma: no cover - its copy's record goes with it
        return False
    changed = _clean(issue, ("description",), words)
    subject = words.clean_title(issue.subject)
    if subject != issue.subject:
        issue.subject, changed = subject, True
    journals = await _in_history(session, issue_id, words)
    if changed or journals:
        await _reindex(session, {(ISSUE, issue_id), *(("journal", journal_id) for journal_id in journals)})
    await _in_derived(session, issue_id, words)
    return changed or bool(journals)


async def _in_history(session: AsyncSession, issue_id: int, words: ErasedWords) -> set[int]:
    """The comments and the old and new texts of the issue's history; the ids of the entries that changed."""
    entries = await session.scalars(
        select(Journal)
        .where(Journal.issue_id == issue_id)
        .order_by(Journal.id)
        .execution_options(populate_existing=True)
    )
    changed = {entry.id for entry in entries if _clean(entry, ("notes", "resolved_summary"), words)}
    details = await session.scalars(
        select(JournalDetail)
        .join(Journal, Journal.id == JournalDetail.journal_id)
        .where(Journal.issue_id == issue_id, JournalDetail.prop_key.in_(("subject", "description")))
        .execution_options(populate_existing=True)
    )
    for detail in details:
        clean = words.clean_title if detail.prop_key == "subject" else words.clean
        for name in ("old_value", "new_value"):
            old = getattr(detail, name)
            new = clean(old) if old else old
            if new != old:
                setattr(detail, name, new)
                changed.add(detail.journal_id)
    return changed


async def _in_derived(session: AsyncSession, issue_id: int, words: ErasedWords) -> None:
    """What repeats the issue's text: link labels, the glossary's excerpts, stored webhook deliveries."""
    from_issue = or_(
        EntityLink.source_issue_id == issue_id,
        EntityLink.source_journal_id.in_(select(Journal.id).where(Journal.issue_id == issue_id)),
    )
    for link in await session.scalars(select(EntityLink).where(from_issue, EntityLink.display_text.is_not(None))):
        _clean(link, ("display_text",), words)
    mentions = await session.scalars(select(ConceptMention).where(ConceptMention.source_issue_id == issue_id))
    stale = [mention.id for mention in mentions if words.clean(mention.passage) != mention.passage]
    if stale:
        await session.execute(delete(ConceptMention).where(id_in(ConceptMention.id, stale)))
        await session.execute(
            delete(ConceptExtractionSource).where(ConceptExtractionSource.source_issue_id == issue_id)
        )
    deliveries = await session.scalars(
        select(WebhookDelivery)
        .where(WebhookDelivery.payload["data"]["issue"]["id"].as_integer() == issue_id)
        .with_for_update()
    )
    for delivery in deliveries:
        payload = words.clean_json(delivery.payload)
        if payload != delivery.payload:
            delivery.payload = payload  # type: ignore[assignment]  # an object stays an object
            delivery.response_body = delivery.last_error = None
    await session.flush()


async def _reindex(session: AsyncSession, keys: set[tuple[str, int]]) -> None:
    """Search text, keywords and vectors made anew from the changed text.

    The old rows are deleted first: the index follows a change by itself, but
    a failure there keeps the old text and only logs it, which must not
    happen here.
    """
    await session.flush()
    await session.execute(
        delete(SearchSource)
        .where(tuple_(SearchSource.source_type, SearchSource.entity_id).in_(sorted(keys)))
        .execution_options(synchronize_session=False)
    )
    await sync_sources(session, keys)


# ---------------------------------------------------------------------------
# Decisions and meetings
# ---------------------------------------------------------------------------


async def _in_decision(session: AsyncSession, decision_id: int, words: ErasedWords) -> bool:
    decision = await session.get(Decision, decision_id, with_for_update=True, populate_existing=True)
    if decision is None:  # pragma: no cover - its copy's record goes with it
        return False
    changed = _clean(decision, ("statement", "rationale"), words)
    title = words.clean_title(decision.title)
    if title != decision.title:
        decision.title, changed = title, True
    if changed:
        await _reindex(session, {(DECISION, decision_id)})
    return changed


async def _in_meeting(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Collection[int], words: ErasedWords
) -> Items:
    """The meeting's own texts, its action items and proposals; the meeting is listed while it has such a text."""
    meeting = await session.scalar(select(Meeting).where(Meeting.conversation_id == conversation.id))
    if meeting is None:
        return {}
    changed = _clean(meeting, ("agenda", "notes", "summary"), words)
    for item in await session.scalars(select(MeetingActionItem).where(MeetingActionItem.meeting_id == meeting.id)):
        text = words.clean_title(item.text)
        if text != item.text:
            item.text, changed = text, True
    await meeting_proposal_redaction.scrub(session, meeting, numbers)
    await session.flush()
    if changed:
        return {f"{MEETING}:{meeting.id}": REPLACED}
    return {f"{MEETING}:{meeting.id}": CHECK} if meeting.notes or meeting.summary else {}
