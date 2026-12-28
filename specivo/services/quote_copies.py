"""Quotes copied into issues and decisions: record them, and list the items that still hold words a redaction hid.

"Create an issue from passages" with ``copy_quote`` copies the quoted words
into the new issue's description, and the issue's history keeps that
version. A redaction changes ``passages.text`` only: the copy is ordinary
issue text, often read by more people than the meeting. So the copy is
recorded (:func:`record`) in ``passage_quote_copies``
(:class:`~specivo.models.passage_quote_copy.PassageQuoteCopy`): the issue,
the passage numbers the words came from and the excerpt's parts at that
moment. The record outlives the ``created_from`` link (an unlink, a link
dropped with its passages): the words stay in the issue, so the record
stays until the issue or the transcript is deleted
(:func:`delete_for_conversations`). A forced replace import makes every
copy of the conversation ``unknown`` (:func:`forget_numbers`): the old
numbers no longer name the words; so does any import into it, and the
delete of a passage a copy names (:func:`forget_numbers_of`).

Every issue created from a selection is recorded, copy or not: its subject
and description are the caller's words, and the dialog fills the subject
from the selection, so they may hold the words in any form (a prefix,
several parts, a paraphrase). The quote the service copied is ``copied``
with every selected passage's number; an issue without it is ``unknown``
(the selected numbers for information).

Two other paths carry the meeting's words into other items, both recorded
``unknown`` (:func:`record_unknown`):

- an issue made from an action item
  (``MeetingActionItemService.create_issue``): its subject is the item's
  text. An item with an excerpt is recorded with the excerpt's numbers. For
  one without, whether its text came from the transcript cannot be known
  (an item's excerpt is cleared when its passages are deleted, a typed item
  may repeat what was said, and a transcript imported later may hold the
  words typed during the meeting), so every action item's issue is
  recorded, with no numbers.
- a decision whose source is an excerpt of the meeting (marked from a
  selection, which the dialog prefills, or named by a passage ref;
  :func:`record_decision`), at create and whenever an update gives it a
  new excerpt. Its record goes with the decision (``ON DELETE CASCADE``).

A redaction goes through at once, never refused because of a copy, and
nothing in the issues or decisions is changed: the redaction's answer lists
the issues and the decisions that still hold a copy of the words
(:func:`copies_for`), and how many meeting proposals citing those passages
had their quote and text cleared (``meeting_proposal_redaction.scrub``), so
whoever redacts can edit them by hand. A copy counts when one of its passage numbers is in
the *lineage* of a redacted number (that number and every number a split or
a merge joined to it, transitively, ``conversations.passage_lineage``): the
words of a copied passage that was later split, or merged into another, are
still found. An ``unknown`` copy (an issue created from passages before
copies were recorded, migration 0179, or one whose transcript was replaced
since) may hold words of any passage, so it matches every redaction of its
conversation. This may list a copy that holds none of the hidden words, never
miss one. In a chat a message keeps its number for good and no history is
older than the records, so there an ``unknown`` copy matches its own numbers
only: a chat runs for years, and every issue ever made from it would be listed.

Chats (``chat_quote_copies``): an issue made from a request is recorded by
:func:`record` too.

Who sees what: the issues and decisions the reader may see are named (ref,
subject or title, url; a decision by the decision log's read rule); the
others are only counted together (``hidden_count``), so a redactor learns
that someone has to edit an item they cannot open, and nothing about it.

In a meeting with any redaction, an issue created from its passages gets
the link (and, in the meeting's project, the anchor) but never the words
(``PassageLinkService.create_issue``): the transcript was found to hold
something that must not spread, and a copy would carry it out of the
meeting's reach before anyone notices.

Not tracked: words copied on from such an issue into another (a copy of its
description by hand or by a feature), words typed from passages not selected,
and ``created_from`` links removed before migration 0179 (no row to backfill).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.passage_link import PassageLink
from specivo.models.passage_quote_copy import QUOTE_COPIED, QUOTE_COPY_UNKNOWN, PassageQuoteCopy
from specivo.schemas.passage_link import PassageRedactOut, QuoteCopiesOut, QuoteCopyItemOut
from specivo.services import meeting_proposal_redaction
from specivo.services.entity_link_types import DECISION, ISSUE
from specivo.services.meeting_link_service import describe_items, visible_items

if TYPE_CHECKING:
    from specivo.conversations.schemas.transcript_review import PassageRedactIn
    from specivo.models.decision import Decision
    from specivo.models.meeting import Meeting
    from specivo.models.user import User

_review = conversations.TranscriptReviewService()


async def copy_forbidden(session: AsyncSession, meeting: Meeting) -> bool:
    """Whether the meeting's words may not be copied into issues: it has a redaction (dialog and service ask)."""
    return await conversations.has_redactions(session, meeting.conversation_id)


def _parts(excerpt: conversations.ExcerptRef) -> list[dict[str, Any]]:
    return [
        {"from": p.number, "to": p.end_number, "span_start": p.span_start, "span_end": p.span_end}
        for p in excerpt.parts
    ]


#: What a copy is made into: ``(ISSUE, issue id)`` or ``(DECISION, decision id)``.
type Target = tuple[str, int]


def _add(
    session: AsyncSession,
    conversation_id: int,
    target: Target,
    state: str,
    numbers: Iterable[int],
    parts: list[dict[str, Any]] | None,
    link_id: int | None = None,
) -> PassageQuoteCopy:
    kind, target_id = target
    if kind not in (ISSUE, DECISION):  # pragma: no cover - the callers name an issue or a decision
        raise ValueError("a quote is copied only into an issue or a decision")
    copy = PassageQuoteCopy(
        conversation_id=conversation_id,
        issue_id=target_id if kind == ISSUE else None,
        decision_id=target_id if kind == DECISION else None,
        link_id=link_id,
        quote_copy=state,
        copied_numbers=sorted(set(numbers)),
        copied_parts=parts,
    )
    session.add(copy)
    return copy


async def _selected_numbers(session: AsyncSession, excerpt: conversations.ExcerptRef) -> set[int]:
    """Every passage the excerpt's parts cover (uncapped), and both ends of each part."""
    numbers = await conversations.excerpt_passage_numbers(session, excerpt.id, conversations.KIND_MEETING)
    return numbers | {n for p in excerpt.parts for n in (p.number, p.end_number) if n is not None}


async def record(
    session: AsyncSession,
    link: PassageLink,
    excerpt: conversations.ExcerptRef,
    quote: conversations.ExcerptQuote | None,
) -> PassageQuoteCopy:
    """Record the copy in the issue of *link* (``created_from``): ``copied`` with *quote*, else ``unknown``.

    The numbers are every selected passage (the excerpt's whole parts, not
    only what a quote cut to the description's limit kept), plus the passages
    the copied words came from: the caller's subject and description may hold
    words of any of them. The parts are the excerpt's at this moment.
    """
    if link.target_issue_id is None:  # pragma: no cover - created_from links target the issue they made
        raise ValueError("a quote is copied only into an issue")
    numbers = await _selected_numbers(session, excerpt)
    if quote is not None:
        numbers |= {p.number for part in quote.parts for p in part.passages}
    state = QUOTE_COPIED if quote is not None else QUOTE_COPY_UNKNOWN
    return _add(session, link.conversation_id, (ISSUE, link.target_issue_id), state, numbers, _parts(excerpt), link.id)


async def record_unknown(
    session: AsyncSession, conversation_id: int, target: Target, excerpt_id: int | None
) -> PassageQuoteCopy:
    """Record that *target* may hold words of any passage of the conversation (``unknown``).

    With *excerpt_id* (an excerpt of the conversation it came from), its
    numbers and parts are kept for information; an excerpt that is gone, or
    of another conversation, adds nothing. The caller holds the
    transcript's lock, which a redaction takes too, so a redaction lists the
    copy or comes after it.
    """
    excerpt = None
    if excerpt_id is not None:
        excerpt = (await conversations.excerpts_by_ids(session, [excerpt_id])).get(excerpt_id)
    if excerpt is None or excerpt.conversation_id != conversation_id:
        return _add(session, conversation_id, target, QUOTE_COPY_UNKNOWN, (), None)
    numbers = await _selected_numbers(session, excerpt)
    return _add(session, conversation_id, target, QUOTE_COPY_UNKNOWN, numbers, _parts(excerpt))


async def record_decision(session: AsyncSession, decision: Decision) -> PassageQuoteCopy | None:
    """Record *decision*, whose source is an excerpt of a meeting, as ``unknown``; None for any other source.

    Its title and statement are the writer's, prefilled from the selection
    by the dialog: they may hold the words in any form.
    """
    from specivo.models.meeting import Meeting

    if decision.source_excerpt_id is None or decision.source_meeting_id is None:
        return None
    meeting = await session.get(Meeting, decision.source_meeting_id)
    if meeting is None:  # pragma: no cover - the source was resolved in this transaction
        return None
    return await record_unknown(session, meeting.conversation_id, (DECISION, decision.id), decision.source_excerpt_id)


async def states_of_links(session: AsyncSession, link_ids: Iterable[int]) -> dict[int, str]:
    """The copy state (``copied`` / ``unknown``) of the links among *link_ids* that made a copy."""
    wanted = sorted(set(link_ids))
    if not wanted:
        return {}
    rows = await session.execute(
        select(PassageQuoteCopy.link_id, PassageQuoteCopy.quote_copy).where(id_in(PassageQuoteCopy.link_id, wanted))
    )
    return {int(link_id): state for link_id, state in rows if link_id is not None}


async def forget_numbers(session: AsyncSession, conversation_id: int) -> None:
    """An import into the conversation: its copies may hold words of any passage now (``unknown``)."""
    await session.execute(
        update(PassageQuoteCopy)
        .where(PassageQuoteCopy.conversation_id == conversation_id, PassageQuoteCopy.quote_copy == QUOTE_COPIED)
        .values(quote_copy=QUOTE_COPY_UNKNOWN)
        .execution_options(synchronize_session=False)
    )


async def forget_numbers_of(session: AsyncSession, passages: Iterable[conversations.PassageRef]) -> None:
    """Passages are about to be deleted: the copies naming them become ``unknown`` (any passage of the meeting)."""
    by_conversation: dict[int, set[int]] = {}
    for passage in passages:
        by_conversation.setdefault(passage.conversation_id, set()).add(passage.number)
    for conversation_id, numbers in sorted(by_conversation.items()):
        await session.execute(
            update(PassageQuoteCopy)
            .where(
                PassageQuoteCopy.conversation_id == conversation_id,
                PassageQuoteCopy.quote_copy == QUOTE_COPIED,
                PassageQuoteCopy.copied_numbers.overlap(sorted(numbers)),
            )
            .values(quote_copy=QUOTE_COPY_UNKNOWN)
            .execution_options(synchronize_session=False)
        )


async def delete_for_conversations(session: AsyncSession, conversation_ids: Iterable[int]) -> None:
    """The transcripts of *conversation_ids* are deleted: their copies' records go with them."""
    wanted = sorted(set(conversation_ids))
    if wanted:
        await session.execute(
            delete(PassageQuoteCopy)
            .where(id_in(PassageQuoteCopy.conversation_id, wanted))
            .execution_options(synchronize_session=False)
        )


async def _copies(
    session: AsyncSession, conversation: conversations.Conversation, numbers: set[int]
) -> list[PassageQuoteCopy]:
    """The conversation's copies that may hold words of *numbers*: those naming one, and in a meeting every
    ``unknown`` one."""
    if not numbers:
        return []
    named = PassageQuoteCopy.copied_numbers.overlap(sorted(numbers))
    if conversation.kind != conversations.KIND_CHAT:
        named = or_(PassageQuoteCopy.quote_copy == QUOTE_COPY_UNKNOWN, named)
    stmt = (
        select(PassageQuoteCopy)
        .where(PassageQuoteCopy.conversation_id == conversation.id, named)
        .order_by(PassageQuoteCopy.id)
    )
    return list((await session.execute(stmt)).scalars())


def _target_of(copy: PassageQuoteCopy) -> Target:
    if copy.issue_id is not None:
        return (ISSUE, copy.issue_id)
    if copy.decision_id is None:  # pragma: no cover - ck_passage_quote_copies_one_target
        raise ValueError("a quote copy names an issue or a decision")
    return (DECISION, copy.decision_id)


async def targets_of(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Iterable[int]
) -> dict[Target, str]:
    """The issues and decisions that may hold a copy of words from passages *numbers* (or their lineage).

    One item may hold several copies: it is named once, "copied" over "unknown".
    """
    lineage = await conversations.passage_lineage(session, conversation, numbers)
    states: dict[Target, str] = {}
    for copy in await _copies(session, conversation, lineage):
        item = _target_of(copy)
        states[item] = QUOTE_COPIED if states.get(item) == QUOTE_COPIED else copy.quote_copy
    return states


async def unattributed(session: AsyncSession, conversation: conversations.Conversation) -> dict[Target, set[int]]:
    """The copies of this conversation and the numbers they name, to find those whose passage is gone."""
    found: dict[Target, set[int]] = {}
    for copy in await session.scalars(
        select(PassageQuoteCopy).where(PassageQuoteCopy.conversation_id == conversation.id)
    ):
        found.setdefault(_target_of(copy), set()).update(copy.copied_numbers)
    return found


async def copies_for(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Iterable[int], reader: User
) -> QuoteCopiesOut:
    """The issues and decisions holding a copy of words from passages *numbers* (or their lineage), for *reader*."""
    states = await targets_of(session, conversation, numbers)
    if not states:
        return QuoteCopiesOut()
    visible = await visible_items(session, reader, list(states))
    nodes = await describe_items(session, visible, (ISSUE, DECISION))
    shown = {
        item: QuoteCopyItemOut(
            kind=cast("Any", item[0]),
            ref=nodes[item].ref,
            title=nodes[item].title,
            url=nodes[item].url or "",
            quote_copy=cast("Any", state),
        )
        for item, state in states.items()
        if item in nodes
    }
    return QuoteCopiesOut(
        issues=[out for item, out in shown.items() if item[0] == ISSUE],
        decisions=[out for item, out in shown.items() if item[0] == DECISION],
        hidden_count=len(states) - len(shown),
    )


async def redact(
    session: AsyncSession, meeting: Meeting, number: int, data: PassageRedactIn, actor: User
) -> PassageRedactOut:
    """Redact passage *number* (``TranscriptReviewService.redact``) and list the issues holding copies of it.

    The redaction is never refused because of a copy and changes no issue.
    The list is read in the same transaction, after the redaction, under the
    meeting's lock it took, so no copy made meanwhile is missed.
    """
    conversation = await conversations.get(session, meeting.conversation_id)
    change = await _review.redact(session, conversation, number, data, actor)
    copies = await copies_for(session, conversation, [number], actor)
    scrubbed = await meeting_proposal_redaction.scrub(session, meeting, [number])
    return PassageRedactOut(
        **dict(change),
        quote_copies=copies,
        proposals_cleared=scrubbed.cleared,
        proposal_results=scrubbed.results,
    )


async def copies_of_redactions(session: AsyncSession, meeting: Meeting, reader: User) -> QuoteCopiesOut:
    """The issues holding a copy of words from any passage the meeting's redactions hid, for the page notice.

    An undone redaction is gone, so its passage counts no more.
    """
    conversation = await conversations.get(session, meeting.conversation_id)
    numbers = await conversations.redacted_numbers(session, conversation)
    if not numbers:
        return QuoteCopiesOut()
    return await copies_for(session, conversation, numbers, reader)
