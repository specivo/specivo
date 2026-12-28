"""The copies of an erased person's words outside the transcript: issues, decisions and what is derived from them.

``quote_copies`` records which issues and decisions were made from passages.
For those, and for the meeting itself, :func:`replace` puts ``[erased]`` where
the words stand (:mod:`~specivo.services.erased_words`): in an issue its
subject, description, comments and the history of all of them; in a decision
its title, statement and rationale; in a meeting its agenda, notes, summary
and action items. The proposals citing the passages are cleared as after a
redaction (``meeting_proposal_redaction``).

What repeats an issue's text goes in the same transaction: its search text
with keywords and vectors, the labels of its links, the glossary's excerpts
of it, and the stored bodies of its webhook deliveries. Notifications name an issue
by id and hold no text. What was already sent (e-mail, webhooks, a mirror) is
out of reach.

No history entry is written and nobody is notified: the text itself says what
happened to it. Every item is reported. ``replaced`` is said only of one that
is recorded to quote these passages, where a copy was found and nothing left
has anything in common with them. All others are ``check``, for a person to
read: nothing was found, a part may be left, or the item can hold words of any
passage. What was made of words nobody knows any more is reported by
:func:`left_over`.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy import ColumnElement, Text, delete, exists, literal_column, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.models.concept import ConceptExtractionSource, ConceptMention
from specivo.models.decision import Decision
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.passage_quote_copy import QUOTE_COPIED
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

#: Fields of an issue, its history and its webhook bodies that hold text people wrote.
_TEXT_FIELDS = frozenset({"subject", "description", "notes", "resolved_summary"})
#: ``ix_webhook_deliveries_issue_id``: spelled as there, since a bound key would not match the index.
_ISSUE_ID_INDEXED: ColumnElement[str] = literal_column(
    "(webhook_deliveries.payload -> 'data' -> 'issue' ->> 'id')", Text
)


async def replace(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Collection[int], words: ErasedWords
) -> Items:
    """Replace the copies of passages *numbers*; what was looked at (``issue:12``) and what became of it.

    Called before the passages are purged, under the conversation's lock,
    which making a copy takes too: no copy made meanwhile is missed.
    """
    items: Items = {}
    for (kind, item_id), state in sorted((await quote_copies.targets_of(session, conversation, numbers)).items()):
        change = _in_issue if kind == ISSUE else _in_decision
        quoted = state == QUOTE_COPIED
        done = await change(session, item_id, words, quoted=quoted)
        items[f"{kind}:{item_id}"] = REPLACED if done and quoted else CHECK
    if conversation.kind == conversations.KIND_MEETING:
        items |= await _in_meeting(session, conversation, numbers, words)
    return items


async def left_over(
    session: AsyncSession, conversation: conversations.Conversation, said: Collection[int], gone: Collection[int]
) -> Items:
    """The items made of passages *said*, and of passages that are not stored at all (*gone*): all to be checked."""
    found = set(await quote_copies.targets_of(session, conversation, said)) if said else set()
    if gone:
        missing = set(gone)
        found |= {
            item
            for item, numbers in (await quote_copies.unattributed(session, conversation)).items()
            if numbers & missing
        }
    return {f"{kind}:{item_id}": CHECK for kind, item_id in found}


async def with_own_text(session: AsyncSession, conversation: conversations.Conversation) -> Items:
    """The conversation's meeting, when it has a text people wrote."""
    items = exists().where(MeetingActionItem.meeting_id == Meeting.id)
    written = or_(Meeting.agenda != "", Meeting.notes != "", Meeting.summary != "", items)
    found = await session.scalar(select(Meeting.id).where(Meeting.conversation_id == conversation.id, written))
    return {} if found is None else {f"{MEETING}:{found}": CHECK}


async def named_numbers(session: AsyncSession, conversation: conversations.Conversation) -> set[int]:
    """Every passage number a copy of this conversation names."""
    return set().union(*(await quote_copies.unattributed(session, conversation)).values())


def _clean(row: Any, names: Collection[str], words: ErasedWords, *, quoted: bool = False) -> bool:
    """Clean the text columns *names* of *row*; whether one changed."""
    changed = False
    for name in names:
        old = getattr(row, name)
        new = words.clean(old, quoted=quoted)
        if new != old:
            setattr(row, name, new)
            changed = True
    return changed


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


async def _in_issue(session: AsyncSession, issue_id: int, words: ErasedWords, *, quoted: bool) -> bool:
    """Clean the issue and what repeats it; whether a copy was there and nothing of the words is left."""
    issue = await session.scalar(
        select(Issue).where(Issue.id == issue_id).with_for_update(of=Issue).execution_options(populate_existing=True)
    )
    if issue is None:  # pragma: no cover - its copy's record goes with it
        return False
    changed = _clean(issue, ("description",), words, quoted=quoted)
    subject = words.clean_title(issue.subject)
    if subject != issue.subject:
        issue.subject, changed = subject, True
    journals = await _in_history(session, issue_id, words, quoted=quoted)
    if changed or journals:
        await _reindex(session, {(ISSUE, issue_id), *(("journal", journal_id) for journal_id in journals)})
    await _in_derived(session, issue_id, words, changed=changed or bool(journals))
    await _in_deliveries(session, issue_id, words, quoted=quoted)
    return (changed or bool(journals)) and not await _has_traces(session, issue, words)


async def _has_traces(session: AsyncSession, issue: Issue, words: ErasedWords) -> bool:
    """Whether the issue, its comments or its history still have something in common with the words."""
    if words.traces(issue.subject) or words.traces(issue.description):
        return True
    comments = await session.execute(
        select(Journal.notes, Journal.resolved_summary).where(Journal.issue_id == issue.id)
    )
    history = await session.execute(
        select(JournalDetail.old_value, JournalDetail.new_value)
        .join(Journal, Journal.id == JournalDetail.journal_id)
        .where(Journal.issue_id == issue.id, JournalDetail.prop_key.in_(("subject", "description")))
    )
    return any(words.traces(text) for row in (*comments.tuples(), *history.tuples()) for text in row)


async def _in_history(session: AsyncSession, issue_id: int, words: ErasedWords, *, quoted: bool) -> set[int]:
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
        for name in ("old_value", "new_value"):
            old = getattr(detail, name)
            new = _clean_value(detail.prop_key, old, words, quoted=quoted)
            if new != old:
                setattr(detail, name, new)
                changed.add(detail.journal_id)
    return changed


async def _in_derived(session: AsyncSession, issue_id: int, words: ErasedWords, *, changed: bool) -> None:
    """What repeats the issue's text: link labels and, once it changed, all of the glossary's excerpts of it.

    An excerpt is a window around a term and rarely a whole message, so none is
    compared. The issue is read for the glossary again as if it was new.
    """
    from_issue = or_(
        EntityLink.source_issue_id == issue_id,
        EntityLink.source_journal_id.in_(select(Journal.id).where(Journal.issue_id == issue_id)),
    )
    for link in await session.scalars(select(EntityLink).where(from_issue, EntityLink.display_text.is_not(None))):
        link.display_text = words.clean_title(link.display_text or "")
    if changed:
        for model in (ConceptMention, ConceptExtractionSource):
            await session.execute(
                delete(model).where(model.source_issue_id == issue_id).execution_options(synchronize_session=False)
            )
    await session.flush()


async def _in_deliveries(session: AsyncSession, issue_id: int, words: ErasedWords, *, quoted: bool) -> None:
    """The stored bodies of webhook deliveries about the issue, also of one that is still to be sent."""
    deliveries = await session.scalars(
        select(WebhookDelivery)
        .where(_ISSUE_ID_INDEXED == str(issue_id))
        .order_by(WebhookDelivery.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for delivery in deliveries:
        payload = {**delivery.payload, "data": _clean_object(delivery.payload["data"], words, quoted=quoted)}
        if payload != delivery.payload:
            delivery.payload = payload
            delivery.response_body = delivery.last_error = None
    await session.flush()


def _clean_value(key: str, value: Any, words: ErasedWords, *, quoted: bool) -> Any:
    """The value of the text field *key*, cleaned as that field is; anything else as it is."""
    if not isinstance(value, str) or key not in _TEXT_FIELDS:
        return value
    return words.clean_title(value) if key == "subject" else words.clean(value, quoted=quoted and key == "description")


def _clean_object(data: dict[str, Any], words: ErasedWords, *, quoted: bool) -> dict[str, Any]:
    """The ``data`` of a webhook body: its text fields, and nothing that only looks like words (a status name)."""
    out = {}
    for key, value in data.items():
        if key in ("issue", "comment") and isinstance(value, dict):
            out[key] = {k: _clean_value(k, v, words, quoted=quoted) for k, v in value.items()}
        elif key == "changes" and isinstance(value, dict):
            out[key] = {field: _clean_change(field, change, words, quoted) for field, change in value.items()}
        else:
            out[key] = _clean_value(key, value, words, quoted=quoted)
    return out


def _clean_change(field: str, change: Any, words: ErasedWords, quoted: bool) -> Any:
    if not isinstance(change, dict):
        return change
    return {side: _clean_value(field, value, words, quoted=quoted) for side, value in change.items()}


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


async def _in_decision(session: AsyncSession, decision_id: int, words: ErasedWords, *, quoted: bool) -> bool:
    """As :func:`_in_issue`."""
    decision = await session.get(Decision, decision_id, with_for_update=True, populate_existing=True)
    if decision is None:  # pragma: no cover - its copy's record goes with it
        return False
    changed = _clean(decision, ("statement", "rationale"), words, quoted=quoted)
    title = words.clean_title(decision.title)
    if title != decision.title:
        decision.title, changed = title, True
    if changed:
        await _reindex(session, {(DECISION, decision_id)})
    texts = (decision.title, decision.statement, decision.rationale)
    return changed and not any(words.traces(text) for text in texts)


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
    await meeting_proposal_redaction.scrub(session, meeting, numbers, keep_summary=True)
    await session.flush()
    return {f"{MEETING}:{meeting.id}": CHECK} if changed else {}  # what else is in it was written by people
