"""Quotes copied into issues: record them, and list the issues that still hold words a redaction hid.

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

A redaction goes through at once, never refused because of a copy, and
nothing in the issues is changed: the redaction's answer lists the issues
that still hold a copy of the words (:func:`copies_for`), so whoever redacts
can edit them by hand. A copy counts when one of its passage numbers is in
the *lineage* of a redacted number (that number and every number a split or
a merge joined to it, transitively, ``conversations.passage_lineage``): the
words of a copied passage that was later split, or merged into another, are
still found. An ``unknown`` copy (an issue created from passages before
copies were recorded, migration 0179, or one whose transcript was replaced
since) may hold words of any passage, so it matches every redaction of its
conversation. This may list a copy that holds none of the hidden words, never
miss one.

Who sees what: the issues the reader may see are named (ref, subject, url);
the others are only counted (``hidden_count``), so a redactor learns that
someone has to edit an issue they cannot open, and nothing about it.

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
from specivo.schemas.passage_link import PassageRedactOut, QuoteCopiesOut, QuoteCopyIssueOut
from specivo.services.entity_link_types import ISSUE
from specivo.services.meeting_link_service import describe_items, visible_items

if TYPE_CHECKING:
    from specivo.conversations.schemas.transcript_review import PassageRedactIn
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


def _add(
    session: AsyncSession, link: PassageLink, state: str, numbers: Iterable[int], parts: list[dict[str, Any]]
) -> PassageQuoteCopy:
    if link.target_issue_id is None:  # pragma: no cover - created_from links target the issue they made
        raise ValueError("a quote is copied only into an issue")
    copy = PassageQuoteCopy(
        conversation_id=link.conversation_id,
        issue_id=link.target_issue_id,
        link_id=link.id,
        quote_copy=state,
        copied_numbers=sorted(set(numbers)),
        copied_parts=parts,
    )
    session.add(copy)
    return copy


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
    numbers = await conversations.excerpt_passage_numbers(session, excerpt.id, conversations.KIND_MEETING)
    numbers |= {n for p in excerpt.parts for n in (p.number, p.end_number) if n is not None}
    if quote is not None:
        numbers |= {p.number for part in quote.parts for p in part.passages}
    state = QUOTE_COPIED if quote is not None else QUOTE_COPY_UNKNOWN
    return _add(session, link, state, numbers, _parts(excerpt))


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


async def _copies(session: AsyncSession, conversation_id: int, numbers: set[int]) -> list[PassageQuoteCopy]:
    """The conversation's copies that may hold words of *numbers*: those naming one, and every ``unknown`` one."""
    if not numbers:
        return []
    stmt = (
        select(PassageQuoteCopy)
        .where(
            PassageQuoteCopy.conversation_id == conversation_id,
            or_(
                PassageQuoteCopy.quote_copy == QUOTE_COPY_UNKNOWN,
                PassageQuoteCopy.copied_numbers.overlap(sorted(numbers)),
            ),
        )
        .order_by(PassageQuoteCopy.id)
    )
    return list((await session.execute(stmt)).scalars())


async def copies_for(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Iterable[int], reader: User
) -> QuoteCopiesOut:
    """The issues holding a copy of words from passages *numbers* (or their lineage), as *reader* may see them."""
    lineage = await conversations.passage_lineage(session, conversation, numbers)
    states: dict[tuple[str, int], str] = {}
    for copy in await _copies(session, conversation.id, lineage):
        # One issue may hold several copies: it is listed once, "copied" over "unknown".
        item = (ISSUE, copy.issue_id)
        states[item] = QUOTE_COPIED if states.get(item) == QUOTE_COPIED else copy.quote_copy
    if not states:
        return QuoteCopiesOut()
    visible = await visible_items(session, reader, list(states))
    nodes = await describe_items(session, visible)
    issues = [
        QuoteCopyIssueOut(
            ref=nodes[item].ref, title=nodes[item].title, url=nodes[item].url or "", quote_copy=cast("Any", state)
        )
        for item, state in states.items()
        if item in nodes
    ]
    return QuoteCopiesOut(issues=issues, hidden_count=len(states) - len(issues))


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
    return PassageRedactOut(**dict(change), quote_copies=copies)


async def copies_of_redactions(session: AsyncSession, meeting: Meeting, reader: User) -> QuoteCopiesOut:
    """The issues holding a copy of words from any passage the meeting's redactions hid, for the page notice.

    An undone redaction is gone, so its passage counts no more.
    """
    conversation = await conversations.get(session, meeting.conversation_id)
    numbers = await conversations.redacted_numbers(session, conversation)
    if not numbers:
        return QuoteCopiesOut()
    return await copies_for(session, conversation, numbers, reader)
