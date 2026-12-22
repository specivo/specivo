"""Undoing a transcript redaction: an instance administrator shows what it hid to every reader again.

The redaction model is in :mod:`specivo.conversations.services.transcript_redaction`;
the operation is :meth:`TranscriptReviewService.undo_redaction
<specivo.conversations.services.transcript_review.TranscriptReviewService.undo_redaction>`.
Like that module, this one reads the hidden text, and it is the only other one
allowed to (``tests/unit/test_redaction_read_paths.py``).

Who may undo (:func:`can_undo`)
    An instance (global) administrator, as a person in a browser session:
    any API key (so every agent, and an administrator's own key), a login
    token sent as ``Authorization: Bearer``, a project administrator and
    everyone else are refused. There is no MCP tool.

What an undo does (:func:`undo`)
    - **The history.** Each row the redaction hid gets its kept original
      back (``old_text``, ``new_text``, ``details``) and its originals row
      goes, unless the lineage of **another** redaction of the conversation
      (as the lineages are now) covers it: then it stays hidden and its
      kept original passes to that redaction (the oldest such), so undoing
      or purging that one later still reaches it.
    - **The passage.** For a span redaction, the hidden words replace the
      placeholder where the redaction left it in ``passages.text``; when
      they do not find it there and no other redaction of the passage left
      a placeholder, they replace the only placeholder in the text (an edit
      before the span moved it). Otherwise (the passage was edited, split,
      merged or deleted since, or the words would make it longer than a
      passage may be) the text stays as it is, and the words are kept
      readable on the ``unredact`` row (``new_text``) instead, so nothing is
      lost: ``span_placed`` is false then. A later redaction of the lineage
      hides that row like any edit.
    - **The record.** The redaction row goes; the ``redact`` row stays, marked
      ``details.undone``, and one ``unredact`` row follows (``details``:
      ``redaction_id``, ``restored_revisions``, ``kept_revisions``,
      ``span_placed``), in the ``redact`` row's month. One audit event
      ``meeting_transcript_redaction_undone`` with ids, the counts and
      ``span_placed``; never text, an offset or a length.
    - A **purged** redaction cannot be undone: its words are gone (the
      service answers 409 ``redaction_purged`` and changes nothing).

The caller calls the passage hooks as an edit does (links and excerpts
follow the text, the search index is refreshed), and it does not unverify
the transcript, as a redaction does not. Once the meeting has no redaction
left, its recording is served to every reader again (``meeting_media_access``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import timestamp_of
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import (
    REDACTED_PLACEHOLDER,
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
)
from specivo.conversations.policy import EVENT_TRANSCRIPT_REDACTION_UNDONE, TranscriptOwner, policy_for
from specivo.conversations.services import passage_revisions
from specivo.conversations.services.transcript_redaction import grow_lineage, involves, lineage_groups
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS

if TYPE_CHECKING:
    from specivo.models.user import User


def can_undo(actor: User) -> bool:
    """Whether *actor* may undo a redaction: an instance administrator in a browser session. Fails closed."""
    access = ports.access()
    return not actor.is_anonymous and access.in_browser(actor) and access.is_instance_admin(actor)


@dataclass(frozen=True, slots=True)
class Undone:
    """What undoing a redaction changed (no text): its ``unredact`` row, the counts, and the passage it changed.

    *placed* is None for a redaction without a span; *old_text* is the
    passage's text before the words went back (None when they did not).
    """

    revision: PassageRevision
    restored: int
    kept: int
    placed: bool | None
    passage: Passage | None
    old_text: str | None


async def _others(
    session: AsyncSession, conversation: Conversation, redaction: PassageRedaction
) -> list[tuple[uuid.UUID, int]]:
    """The conversation's other redactions, oldest first: their ids and passage numbers."""
    rows = await session.execute(
        select(PassageRedaction.id, PassageRedaction.passage_number)
        .join(
            PassageRevision,
            (PassageRevision.kind == PassageRedaction.kind) & (PassageRevision.id == PassageRedaction.revision_id),
        )
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            PassageRedaction.id != redaction.id,
        )
        .order_by(PassageRevision.seq)
    )
    return [(rid, int(number)) for rid, number in rows.all()]


async def _restore_history(
    session: AsyncSession,
    conversation: Conversation,
    redaction: PassageRedaction,
    others: list[tuple[uuid.UUID, int]],
) -> tuple[int, int]:
    """Give the rows *redaction* hid their text back; how many were restored and how many stay hidden.

    A row that the lineage of another redaction covers (as the lineages are
    now) stays hidden: its kept original passes to that redaction, the
    oldest one, so undoing or purging that one later still reaches it.
    """
    groups = await lineage_groups(session, conversation)
    keepers = [(rid, grow_lineage(groups, number)) for rid, number in others]
    found = await session.execute(
        select(PassageRevisionOriginal, PassageRevision)
        .join(
            PassageRevision,
            (PassageRevision.kind == PassageRevisionOriginal.kind)
            & (PassageRevision.id == PassageRevisionOriginal.revision_id),
        )
        .where(
            PassageRevisionOriginal.kind == conversation.kind,
            PassageRevisionOriginal.redaction_id == redaction.id,
        )
        .execution_options(populate_existing=True)
    )
    restored = kept = 0
    for original, row in found.all():
        keeper = next((rid for rid, lineage in keepers if involves(row, lineage)), None)
        if keeper is not None:
            original.redaction_id = keeper
            kept += 1
            continue
        row.old_text, row.new_text = original.old_text, original.new_text
        row.details = dict(original.details) if original.details is not None else None
        await session.delete(original)
        restored += 1
    # Before the redaction goes: its delete cascades to the originals still pointing at it.
    await session.flush()
    return restored, kept


def _put_back(text: str, redaction: PassageRedaction, *, alone: bool) -> str | None:
    """*text* with the redaction's words in place of its placeholder; None when that cannot be found.

    The placeholder is looked for where the redaction left it; else, when no
    other redaction of the passage left one (*alone*), as the only one in the
    text (an edit before it moved it). The text may not grow past the passage
    text limit.
    """
    if redaction.text is None or redaction.start is None:
        return None
    mark = REDACTED_PLACEHOLDER
    at = redaction.start
    if text[at : at + len(mark)] != mark:
        if not alone or text.count(mark) != 1:
            return None
        at = text.index(mark)
    restored = text[:at] + redaction.text + text[at + len(mark) :]
    return restored if len(restored) <= TRANSCRIPT_MAX_PASSAGE_CHARS else None


async def _restore_span(
    session: AsyncSession, conversation: Conversation, redaction: PassageRedaction, *, alone: bool
) -> tuple[bool | None, Passage | None, str | None]:
    """Put the hidden words back into the passage: (placed, the passage, its text before); None: no span."""
    if redaction.text is None:
        return None, None, None
    passage = await session.scalar(
        select(Passage)
        .where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            Passage.number == redaction.passage_number,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    restored = _put_back(passage.text, redaction, alone=alone) if passage is not None else None
    if passage is None or restored is None:
        return False, None, None
    old_text = passage.text
    passage.text = restored
    return True, passage, old_text


async def undo(
    session: AsyncSession,
    conversation: Conversation,
    owner: TranscriptOwner,
    actor: User,
    redaction: PassageRedaction,
) -> Undone:
    """Undo *redaction*: every reader sees what it hid again; see the module docstring.

    The caller holds the meeting's row lock, has checked :func:`can_undo` and
    that the redaction was not purged.
    """
    policy = policy_for(conversation.kind)
    others = await _others(session, conversation, redaction)
    restored, kept = await _restore_history(session, conversation, redaction, others)
    alone = all(number != redaction.passage_number for _rid, number in others)
    placed, passage, old_text = await _restore_span(session, conversation, redaction, alone=alone)
    marker = await session.get(PassageRevision, (redaction.kind, redaction.revision_id))
    at = timestamp_of(marker.id) if marker is not None else policy.base_time(owner)
    if marker is not None:
        marker.details = {**(marker.details or {}), "undone": True}
    counts = {"restored_revisions": restored, "kept_revisions": kept, "span_placed": placed}
    row = passage_revisions.record(
        session,
        conversation,
        actor,
        "unredact",
        at=at,
        passage_number=redaction.passage_number,
        # Words that found no place in the passage stay readable here; a later redaction hides them again.
        new_text=redaction.text if placed is False else None,
        details={"redaction_id": str(redaction.id), **counts},
    )
    await session.flush()
    await policy.audit(
        session,
        owner,
        actor,
        EVENT_TRANSCRIPT_REDACTION_UNDONE,
        {
            "passage_number": redaction.passage_number,
            "redaction_id": str(redaction.id),
            "revision_id": str(redaction.revision_id),
            "unredact_revision_id": str(row.id),
            **counts,
        },
    )
    await session.delete(redaction)
    await session.flush()
    return Undone(row, restored, kept, placed, passage, old_text)
