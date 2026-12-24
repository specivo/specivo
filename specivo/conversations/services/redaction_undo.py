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
      goes, unless the lineage of **another, later** redaction of the
      conversation (as the lineages are now) covers it, one that would have
      hidden it: then it stays hidden and its kept original passes to that
      redaction (the oldest unpurged one), so undoing or purging that one
      later still reaches it. Passed to a purged one (none unpurged left),
      the original is emptied first: a purged redaction keeps no text.
    - **The passage.** For a span redaction, the hidden words replace the
      placeholder where the redaction left it in ``passages.text``; when
      they do not find it there and no other redaction of the lineage
      exists, they replace the only placeholder in the text (an edit before
      the span moved it). A **later redaction of the lineage may cover the
      placeholder** (its own hidden span holds a placeholder, or starts
      where this one did; a purged span redaction, whose extent is gone,
      counts too): the placeholder is then not taken for this redaction's.
    - **Words with no place** (the passage was edited, split, merged or
      deleted since, a later redaction covers the placeholder, or the words
      would make the passage longer than it may be): the text stays as it
      is, ``span_placed`` is false, and the words go on the ``unredact`` row
      (``details.unplaced`` says how). ``shown``: no other redaction of the
      lineage exists, they are its ``new_text`` for every reader (a later
      redaction of the lineage hides that row like any edit). ``hidden``:
      the row holds the placeholder and the words are its kept original,
      owned by the covering redaction, else the oldest unpurged one of the
      lineage, in that redaction's month; only a reader allowed to see
      redacted text reads them, undoing that redaction shows them, purging
      it deletes them. ``purged``: the covering redaction, or every other
      one of the lineage, was purged; the words are not kept at all.
    - **The record.** The redaction row goes; the ``redact`` row stays, marked
      ``details.undone``, and one ``unredact`` row follows (``details``:
      ``redaction_id``, ``redact_seq`` (the ``redact`` row's place in the
      history, so a later undo knows which redactions would have hidden the
      words the row keeps), ``restored_revisions``, ``kept_revisions``,
      ``span_placed``, ``unplaced``), in the ``redact`` row's month (or the
      month of the redaction that keeps its words). ``restored_revisions``
      counts only rows that got text back: an original that a purge of
      another redaction of the lineage had emptied already gives nothing back
      and is not counted. A history row kept
      hidden for another redaction moves into that redaction's month, with
      its original, so no row points across months. One audit event
      ``meeting_transcript_redaction_undone`` with ids, the counts and
      ``span_placed``; never text, an offset or a length. Its
      ``unredact_revision_id`` is the row's id at the time of the undo: a
      later redaction (or the undo of one) may move the row to another month
      with a new id, and the audit log is never rewritten. The row stays
      findable by ``details.redaction_id``.
    - A **purged** redaction cannot be undone: its words are gone (the
      service answers 409 ``redaction_purged`` and changes nothing).

The caller calls the passage hooks as an edit does (links and excerpts
follow the text, the search index is refreshed), and it does not unverify
the transcript, as a redaction does not. Once the meeting has no redaction
left, its recording is served to every reader again (``meeting_media_access``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import month_of, timestamp_of, uuid7_at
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
from specivo.conversations.services.transcript_redaction import grow_lineage, involves, lineage_groups, shift_spans
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS

if TYPE_CHECKING:
    from specivo.models.user import User


def can_undo(actor: User) -> bool:
    """Whether *actor* may undo a redaction: an instance administrator in a browser session. Fails closed."""
    access = ports.access()
    return not actor.is_anonymous and access.in_browser(actor) and access.is_instance_admin(actor)


#: Where the words of a span that found no place in the passage went (module docstring).
Unplaced = Literal["shown", "hidden", "purged"]


@dataclass(frozen=True, slots=True)
class Undone:
    """What undoing a redaction changed (no text): its ``unredact`` row, the counts, and the passage it changed.

    *placed* is None for a redaction without a span; *unplaced* says where
    words that were not placed went; *old_text* is the passage's text before
    the words went back (None when they did not).
    """

    revision: PassageRevision
    restored: int
    kept: int
    placed: bool | None
    unplaced: Unplaced | None
    passage: Passage | None
    old_text: str | None


@dataclass(frozen=True, slots=True)
class _Other:
    """Another redaction of the conversation: its place in the history, its kind and its lineage as it is now."""

    redaction: PassageRedaction
    seq: int
    history_only: bool
    lineage: set[int]

    @property
    def at(self) -> datetime:
        """The time of its ``redact`` row, so of its month."""
        return timestamp_of(self.redaction.revision_id)


async def _others(
    session: AsyncSession, conversation: Conversation, redaction: PassageRedaction
) -> tuple[int, list[_Other]]:
    """The seq of *redaction*'s ``redact`` row, and the conversation's other redactions, oldest first."""
    rows = (
        await session.execute(
            select(PassageRedaction, PassageRevision.seq, PassageRevision.details)
            .join(
                PassageRevision,
                (PassageRevision.kind == PassageRedaction.kind) & (PassageRevision.id == PassageRedaction.revision_id),
            )
            .where(PassageRedaction.kind == conversation.kind, PassageRedaction.conversation_id == conversation.id)
            .order_by(PassageRevision.seq)
        )
    ).all()
    groups = await lineage_groups(session, conversation)
    own = next(int(seq) for red, seq, _details in rows if red.id == redaction.id)
    others = [
        _Other(red, int(seq), bool((details or {}).get("history_only")), grow_lineage(groups, red.passage_number))
        for red, seq, details in rows
        if red.id != redaction.id
    ]
    return own, others


async def _hand_over(
    session: AsyncSession, original: PassageRevisionOriginal, row: PassageRevision, keeper: _Other
) -> None:
    """Make *keeper* the owner of *row*'s kept original, moving both into its month when they are not there."""
    if month_of(row.id) == month_of(keeper.redaction.revision_id):
        original.redaction_id = keeper.redaction.id
        return
    values = {"old_text": original.old_text, "new_text": original.new_text, "details": original.details}
    await session.delete(original)
    await session.flush()
    row.id = uuid7_at(keeper.at)
    await session.flush()
    session.add(
        PassageRevisionOriginal(
            kind=row.kind,
            revision_id=row.id,
            conversation_id=row.conversation_id,
            redaction_id=keeper.redaction.id,
            **values,
        )
    )


def _words_since(row: PassageRevision) -> int:
    """Where in the history *row*'s words date from: its seq, or for an ``unredact`` row its ``redact`` row's.

    The words an ``unredact`` row keeps were hidden since that redaction, so
    every redaction made after it would have hidden them too.
    """
    since = (row.details or {}).get("redact_seq") if row.action == "unredact" else None
    return since if isinstance(since, int) and not isinstance(since, bool) else row.seq


def _keeper_of(row: PassageRevision, others: list[_Other]) -> _Other | None:
    """The redaction that would hide *row* without the one undone: made after it, its lineage covering it.

    The oldest unpurged one; else the oldest purged one, which keeps only the
    mark that the row was hidden. An earlier redaction never hid the row.
    """
    since = _words_since(row)
    later = [other for other in others if other.seq > since and involves(row, other.lineage)]
    return next((other for other in later if other.redaction.purged_at is None), later[0] if later else None)


async def _restore_history(
    session: AsyncSession, conversation: Conversation, redaction: PassageRedaction, others: list[_Other]
) -> tuple[int, int]:
    """Give the rows *redaction* hid their text back; how many were restored and how many stay hidden.

    A row that the lineage of a later redaction covers (as the lineages are
    now) stays hidden: its kept original passes to that redaction
    (:func:`_keeper_of`), so undoing or purging it later still reaches it.
    """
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
        keeper = _keeper_of(row, others)
        if keeper is not None:
            if keeper.redaction.purged_at is not None:  # a purged redaction keeps no text
                original.old_text, original.new_text = row.old_text, row.new_text
                original.details = dict(row.details) if row.details is not None else None
            await _hand_over(session, original, row, keeper)
            kept += 1
            continue
        # A purge of another redaction of the lineage may have emptied this original already: it then
        # holds what the row holds, nothing comes back, and the row is not counted as restored.
        emptied = (row.old_text, row.new_text, row.details) == (original.old_text, original.new_text, original.details)
        row.old_text, row.new_text = original.old_text, original.new_text
        row.details = dict(original.details) if original.details is not None else None
        await session.delete(original)
        restored += 0 if emptied else 1
    # Before the redaction goes: its delete cascades to the originals still pointing at it.
    await session.flush()
    return restored, kept


def _covering(redaction: PassageRedaction, seq: int, lineage: list[_Other]) -> _Other | None:
    """A later redaction of the lineage that may hide *redaction*'s placeholder (module docstring), oldest first."""
    for other in lineage:
        red = other.redaction
        if other.seq < seq or other.history_only:
            continue
        if red.purged_at is not None:  # its extent is gone: it may have covered the placeholder
            return other
        if red.text is not None and (REDACTED_PLACEHOLDER in red.text or red.start == redaction.start):
            return other
    return None


def _put_back(text: str, redaction: PassageRedaction, *, alone: bool) -> tuple[str, int] | None:
    """*text* with the redaction's words in place of its placeholder; None when that cannot be found.

    The placeholder is looked for where the redaction left it; else, when no
    other redaction of the lineage exists (*alone*), as the only one in the
    text (an edit before it moved it). The text may not grow past the passage
    text limit. The caller has made sure no later redaction covers it.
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
    return (restored, at) if len(restored) <= TRANSCRIPT_MAX_PASSAGE_CHARS else None


async def _restore_span(
    session: AsyncSession, conversation: Conversation, redaction: PassageRedaction, *, alone: bool
) -> tuple[bool, Passage | None, str | None]:
    """Put the hidden words back into the passage: (placed, the passage, its text before)."""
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
    found = _put_back(passage.text, redaction, alone=alone) if passage is not None else None
    if passage is None or found is None or redaction.text is None:
        return False, None, None
    old_text = passage.text
    passage.text, at = found
    # The placeholders after it move with the words (their redactions keep pointing at them).
    mark = len(REDACTED_PLACEHOLDER)
    await shift_spans(session, conversation, redaction.passage_number, at + mark, len(redaction.text) - mark)
    return True, passage, old_text


@dataclass(frozen=True, slots=True)
class _Span:
    """What became of the span: placed, and if not, where its words go and which redaction keeps them."""

    placed: bool | None
    unplaced: Unplaced | None = None
    keeper: _Other | None = None
    passage: Passage | None = None
    old_text: str | None = None


async def _settle_span(
    session: AsyncSession, conversation: Conversation, redaction: PassageRedaction, seq: int, others: list[_Other]
) -> _Span:
    """Place the span's words, or decide where they go (module docstring)."""
    if redaction.text is None:
        return _Span(None)
    lineage = [other for other in others if redaction.passage_number in other.lineage]
    covering = _covering(redaction, seq, lineage)
    if covering is None:
        placed, passage, old_text = await _restore_span(session, conversation, redaction, alone=not lineage)
        if placed:
            return _Span(True, passage=passage, old_text=old_text)
        if not lineage:
            return _Span(False, "shown")
    keeper = covering or next((other for other in lineage if other.redaction.purged_at is None), None)
    if keeper is None or keeper.redaction.purged_at is not None:
        return _Span(False, "purged")
    return _Span(False, "hidden", keeper)


def _keep_hidden(session: AsyncSession, row: PassageRevision, words: str, keeper: _Other) -> None:
    """Keep *words* as the original of the ``unredact`` *row*, owned by *keeper*; the row holds the placeholder."""
    session.add(
        PassageRevisionOriginal(
            kind=row.kind,
            revision_id=row.id,
            conversation_id=row.conversation_id,
            redaction_id=keeper.redaction.id,
            old_text=None,
            new_text=words,
            details=dict(row.details) if row.details is not None else None,
        )
    )


async def undo(
    session: AsyncSession,
    conversation: Conversation,
    owner: TranscriptOwner,
    actor: User,
    redaction: PassageRedaction,
) -> Undone:
    """Undo *redaction*: every reader sees what it hid again, but what another redaction covers; module docstring.

    The caller holds the meeting's row lock, has checked :func:`can_undo` and
    that the redaction was not purged.
    """
    policy = policy_for(conversation.kind)
    seq, others = await _others(session, conversation, redaction)
    restored, kept = await _restore_history(session, conversation, redaction, others)
    span = await _settle_span(session, conversation, redaction, seq, others)
    marker = await session.get(PassageRevision, (redaction.kind, redaction.revision_id))
    at = timestamp_of(redaction.revision_id)
    if marker is not None:
        marker.details = {**(marker.details or {}), "undone": True}
    counts: dict[str, Any] = {
        "restored_revisions": restored,
        "kept_revisions": kept,
        "span_placed": span.placed,
        "unplaced": span.unplaced,
    }
    row = passage_revisions.record(
        session,
        conversation,
        actor,
        "unredact",
        at=span.keeper.at if span.keeper is not None else at,
        passage_number=redaction.passage_number,
        new_text={"shown": redaction.text, "hidden": REDACTED_PLACEHOLDER, "purged": REDACTED_PLACEHOLDER}.get(
            span.unplaced or ""
        ),
        details={"redaction_id": str(redaction.id), "redact_seq": seq, **counts},
    )
    await session.flush()
    if span.keeper is not None and redaction.text is not None:
        _keep_hidden(session, row, redaction.text, span.keeper)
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
    await session.flush()
    await session.delete(redaction)
    await session.flush()
    return Undone(row, restored, kept, span.placed, span.unplaced, span.passage, span.old_text)
