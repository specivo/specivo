"""Quotes copied into issues: record them, and list the issues that still hold words a redaction hid.

"Create an issue from passages" with ``copy_quote`` copies the quoted words
into the new issue's description, and the issue's history keeps that
version. A redaction changes ``passages.text`` only: the copy is ordinary
issue text, often read by more people than the meeting. So the copy is
recorded on the issue's ``created_from`` link (:func:`record`): the passage
numbers the words came from and the excerpt's parts at that moment
(``PassageLink.quote_copy``, ``copied_numbers``, ``copied_parts``,
``quote_copied_at``).

A redaction goes through at once, never refused because of a copy, and
nothing in the issues is changed: the redaction's answer lists the issues
that still hold a copy of the words (:func:`copies_for`), so whoever redacts
can edit them by hand. A copy counts when one of its passage numbers is in
the *lineage* of a redacted number (that number and every number a split or
a merge joined to it, transitively, ``conversations.passage_lineage``): the
words of a copied passage that was later split, or merged into another, are
still found. This may list a copy that holds none of the hidden words (a
span elsewhere in the passage), never miss one. Links made before copies
were recorded are ``unknown`` and count as copied (migration 0179).

Who sees what: the issues the reader may see are named (ref, subject, url);
the others are only counted (``hidden_count``), so a redactor learns that
someone has to edit an issue they cannot open, and nothing about it.

In a meeting with any redaction, an issue created from its passages gets
the link (and, in the meeting's project, the anchor) but never the words
(``PassageLinkService.create_issue``): the transcript was found to hold
something that must not spread, and a copy would carry it out of the
meeting's reach before anyone notices.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.utils import utcnow
from specivo.models.passage_link import LINK_CREATED_FROM, QUOTE_COPIED, PassageLink
from specivo.schemas.passage_link import PassageRedactOut, QuoteCopiesOut, QuoteCopyIssueOut
from specivo.services.entity_link_types import ISSUE
from specivo.services.meeting_link_service import describe_items, visible_items

if TYPE_CHECKING:
    from specivo.conversations.schemas.transcript_review import PassageRedactIn
    from specivo.models.meeting import Meeting
    from specivo.models.user import User

_review = conversations.TranscriptReviewService()


def record(link: PassageLink, excerpt: conversations.ExcerptRef, quote: conversations.ExcerptQuote) -> None:
    """Record on *link* (``created_from``) that *quote* of *excerpt* was copied into its issue.

    The numbers are the passages the copied words came from (a quote cut to
    the description's limit names only what it holds); the parts are the
    excerpt's at this moment.
    """
    link.quote_copy = QUOTE_COPIED
    link.quote_copied_at = utcnow()
    link.copied_numbers = sorted({p.number for part in quote.parts for p in part.passages})
    link.copied_parts = [
        {"from": p.number, "to": p.end_number, "span_start": p.span_start, "span_end": p.span_end}
        for p in excerpt.parts
    ]


async def _copy_links(session: AsyncSession, conversation_id: int, numbers: set[int]) -> list[PassageLink]:
    """The ``created_from`` links of the conversation whose copy took words from any of *numbers*."""
    if not numbers:
        return []
    stmt = (
        select(PassageLink)
        .where(
            PassageLink.conversation_id == conversation_id,
            PassageLink.link_type == LINK_CREATED_FROM,
            PassageLink.quote_copy.is_not(None),
            PassageLink.copied_numbers.overlap(sorted(numbers)),
        )
        .order_by(PassageLink.id)
    )
    return list((await session.execute(stmt)).scalars())


async def copies_for(
    session: AsyncSession, conversation: conversations.Conversation, numbers: Iterable[int], reader: User
) -> QuoteCopiesOut:
    """The issues holding a copy of words from passages *numbers* (or their lineage), as *reader* may see them."""
    lineage = await conversations.passage_lineage(session, conversation, numbers)
    links = await _copy_links(session, conversation.id, lineage)
    states: dict[tuple[str, int], str] = {}
    for link in links:
        if link.target_issue_id is not None:
            # One issue may hold several copies (one per link): it is listed once, "copied" over "unknown".
            item = (ISSUE, link.target_issue_id)
            states[item] = QUOTE_COPIED if states.get(item) == QUOTE_COPIED else cast("str", link.quote_copy)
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
    return PassageRedactOut(**change.model_dump(), quote_copies=copies)


async def copies_of_redactions(session: AsyncSession, meeting: Meeting, reader: User) -> QuoteCopiesOut:
    """The issues holding a copy of words from any passage the meeting's redactions hid, for the page notice.

    An undone redaction is gone, so its passage counts no more.
    """
    conversation = await conversations.get(session, meeting.conversation_id)
    numbers = await conversations.redacted_numbers(session, conversation)
    if not numbers:
        return QuoteCopiesOut()
    return await copies_for(session, conversation, numbers, reader)
