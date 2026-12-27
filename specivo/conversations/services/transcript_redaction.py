"""Redaction of transcript text: hide a secret said in a meeting from everyone but administrators.

The operation itself is :meth:`TranscriptReviewService.redact
<specivo.conversations.services.transcript_review.TranscriptReviewService.redact>`; this
module stores what it hides and decides who sees it again.

Who may redact
    Whoever may review the transcript (``manage_meetings``), as a person in a
    browser session: any API key, and so every agent, and a login token sent
    as ``Authorization: Bearer`` (anything holding it can send it) get 403
    ``api_key_not_allowed``.

Who sees redacted text (:func:`can_see_redacted`)
    Only a person in a **browser session** (not a login token) who is a
    global administrator or holds ``manage_project`` in the meeting's project
    (the project administrator role, or a role with ``*``). Everyone else,
    participants, managers of meetings, every API key (agents, and an
    administrator's own key) and a login token included, sees
    :data:`REDACTED_PLACEHOLDER`.

What a redaction does (:func:`apply`)
    - **The passage.** A span (code points, widened to whole characters by
      :func:`specivo.conversations.services.transcript_text.redaction_span`) or the whole
      text is replaced by the placeholder in ``passages.text``. The hidden
      span is kept in ``passage_redactions.text``.
    - **The history.** Every earlier row of the passage's *lineage* that
      holds text (``edit_text``, ``split``, ``merge``, ``delete``) has its
      text fields replaced, whole, by the placeholder (``old_text``,
      ``new_text`` and the text keys of ``details``,
      :data:`REVISION_TEXT_DETAIL_KEYS`), and a split's offsets into that
      text (``at``, ``requested_at``) are dropped; the values it had are kept in
      ``passage_revision_originals``. The lineage is every passage number
      joined to this one by a split or a merge, transitively, so the text of
      a passage that was cut from, or merged into, this one is hidden too.
      Whole fields, not occurrences of the span: an earlier version may hold
      the secret spelled differently (a mis-transcription corrected later),
      which a search for the span would miss. Actions, numbers, times,
      speakers and who made each change stay readable.
    - **The attachments** of a chat message: the names and texts of all of
      them, also when only a span is hidden
      (:mod:`~specivo.conversations.services.message_attachments`); what they
      were is kept in ``passage_redactions.attachments``. A message without
      text (a voice message nobody transcribed) has no span to keep.
    - **A message its source deleted** is hidden whole when the source says
      so (``details.reason`` ``source_deleted``).
    - **A history-only redaction.** A deleted passage's number can still be
      redacted: only its lineage's history is hidden, and the redaction has
      no span. A number merged into a passage that is still there is
      refused (409 ``passage_merged``, ``details.into``): its words live on
      in that passage, which is the one to redact.
    - **Nothing to hide** (a repeat): nothing is written.
    - The passage may not grow past the passage text limit (422
      ``passage_too_long``, hiding fewer characters than the placeholder has).
    - One ``redact`` revision row (``details``: ``numbers``,
      ``redaction_id``, ``whole``, ``history_only``, ``hidden_revisions``) and
      one audit event ``meeting_transcript_redacted`` with the same details;
      neither holds any text, offset or length.

Storage rule: **the placeholder is what is stored** in ``passages`` and
``passage_revisions``; the hidden text lives only in ``passage_redactions``
and ``passage_revision_originals``, and only this module and its undo
(:mod:`~specivo.conversations.services.redaction_undo`) read those two
tables (a test enforces it). So any reader of passages or history, also one
added later (passage search, quotes, MCP, the context pack), is safe by
construction, and the only way back to the text is through
:func:`can_see_redacted`.

Verification: a redaction does **not** unverify the transcript. It hides,
it does not correct: what the verifier checked still stands, and asking for
a new verification after each redaction would only discourage redacting.
The ``redact`` row in the history shows that it happened after.

Search and embeddings: passages are not indexed yet. Passage search must
index ``passages.text`` only (never these tables or revision text), and the
re-index hook it registers (``passage_hooks.register_reindex``) is called
with the redacted passage's id, after which it must replace the passage's
chunks and their embeddings in the same transaction, so no snippet or
vector of the old text survives.

Passage links: a link span overlapping the hidden span is widened or moved
to cover the placeholder (``passage_hooks.on_redact``); a quote is always
re-read from ``passages.text``, never stored with the link.

Recording: while a meeting has a redaction, its recording is served only to
a reader who may see redacted text (``meeting_media_access``): the audio
still holds the words, and the passage times point at them.

Imports: a transcript import into a meeting with redactions needs ``force_redactions``
(409 ``transcript_has_redactions`` otherwise), since a file imported again
brings the hidden words back under new numbers. That is an undo by another
route, so it also needs the undo right (``redaction_undo.can_undo``; 403
``transcript_redactions_forbidden`` for anyone else, audited), in every mode.
Once a redaction of the meeting was purged (:func:`has_purged_redactions`) no
import is taken at all, from anyone, administrators included, in either mode
and whatever the flags (403 ``transcript_purged_redactions``, audited): the
purge made the words unrecoverable and the undo refuses it, so an import,
which would bring them back from the original file, must refuse it too.

Span offsets go stale when the passage changes, so a span needs the
passage's ``lock_version`` (409 when it changed); a whole passage does not.
The kept ``start`` / ``end`` of the passage's other redactions follow the
placeholder when a redaction or an undo changes the text before them
(:func:`shift_spans`); text edits do not move them.

Purge (:func:`purge`): a signed-in administrator (the same people as
:func:`can_see_redacted`) may delete what a redaction hid, for good, so
nobody can read it any more, administrators included. It sets the
redaction's ``start``, ``end`` and ``text`` to NULL (``purged_at``,
``purged_by_id`` say when and who), overwrites the kept originals of every
history row of the passage's lineage with what the row itself holds (the
placeholder), whichever redaction of the lineage kept them, because an
earlier version may hold the purged words too, and marks the ``redact``
row (``details.purged``). The originals rows stay, emptied, as the mark
that their revision was hidden (``redacted: true``), so a later redaction
does not hide them again. The ``redact`` row stays in the history. One audit
event ``meeting_transcript_redaction_purged`` with ids and a count, never
text. A second purge of the same redaction writes nothing. Nothing else
holds the words: ``passages`` and ``passage_revisions`` hold the placeholder
since the redaction, glossary mentions of the passage went with it, links
and excerpts keep no copy, and there is no passage search index or
embedding; a copy kept elsewhere (the speech service's transcript waiting
for an import) is dropped by the hook registered for it
(``passage_hooks.register_purged``). What a purge cannot reach: old row
versions until PostgreSQL vacuums them, the WAL and backups (the operator
guide says how to age them out), the meeting's recording (the audio still holds the words), and an
issue made with "Copy the quote".

A deleted chat message (:func:`forget_deleted`) loses all of it: the texts of
its history read ``[deleted]``, the originals go, and its redactions are
purged by whoever deleted the message.

Undo (:mod:`specivo.conversations.services.redaction_undo`): an instance
administrator in a browser session may undo a redaction that was not purged:
the rows it hid, and that no other redaction still covers, and the span in
the passage get their text back. That module is the only other reader of the
two tables.

Deleting the meeting deletes its conversation, and this text with it
(``CASCADE`` inside schema ``conv``).

Keys: a redaction, its ``redact`` revision row, the rows it hides and their
originals all sit in one month partition, so no row points across months
(which would keep a month in the default partition and refuse its drop). The
redaction and its ``redact`` row take the time of the passage's id (for a
redaction of the history alone, of the newest row it hides), never an older
month than the passage's, so retention cannot drop the redaction and keep the
passage; the originals are keyed by the id of the revision they belong to; a
hidden row of another month (a lineage that spans a month boundary) is moved
into the redaction's month first, with a new id and the same ``seq``. Nothing
points at such a row yet: only a redaction's originals do, and it has none.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, delete, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import month_of, timestamp_of, uuid7_at
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import (
    DELETED_PLACEHOLDER,
    REDACTED_PLACEHOLDER,
    REVISION_TEXT_DETAIL_KEYS,
    STATE_DELETED,
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
)
from specivo.conversations.policy import (
    EVENT_TRANSCRIPT_REDACTED,
    EVENT_TRANSCRIPT_REDACTION_PURGED,
    TranscriptOwner,
    policy_for,
)
from specivo.conversations.schemas.transcript_review import HiddenAttachment, PassageRedactionOut
from specivo.conversations.services import message_attachments, passage_hooks, passage_revisions
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

#: Revision actions whose rows hold transcript text (an ``unredact`` row only when its words could not be placed).
TEXT_ACTIONS: tuple[str, ...] = ("edit_text", "split", "merge", "delete", "unredact")
#: Keys of a hidden row's ``details`` that are offsets into the hidden text (they would give its length away).
OFFSET_DETAIL_KEYS: tuple[str, ...] = ("at", "requested_at")
#: Revision actions that join passage numbers into one lineage.
LINEAGE_ACTIONS: tuple[str, ...] = ("split", "merge")


async def can_see_redacted(session: AsyncSession, reader: User, project_id: int) -> bool:
    """Whether *reader* may see redacted text of a meeting in *project_id*; see the module docstring.

    Fails closed: anything but a person in a browser session (an API key, an
    agent, a login token, a task, the anonymous visitor) is refused before any
    permission is read.
    """
    access = ports.access()
    if reader.is_anonymous or not access.in_browser(reader):
        return False
    return await access.has_permission(session, reader, project_id, "manage_project")


@dataclass(frozen=True, slots=True)
class RevisionText:
    """The text fields of one revision row as a reader sees them."""

    old_text: str | None
    new_text: str | None
    details: dict[str, Any] | None
    redacted: bool


async def revision_texts(
    session: AsyncSession, conversation: Conversation, reader: User, rows: list[PassageRevision]
) -> dict[uuid.UUID, RevisionText]:
    """The text fields of *rows* for *reader*: as stored, or the originals for a reader allowed to see them.

    Every read of revision text goes through here.
    """
    ids = [r.id for r in rows]
    originals: dict[uuid.UUID, PassageRevisionOriginal] = {}
    if ids:
        found = await session.scalars(
            select(PassageRevisionOriginal).where(
                PassageRevisionOriginal.kind == conversation.kind, PassageRevisionOriginal.revision_id.in_(ids)
            )
        )
        originals = {o.revision_id: o for o in found}
    privileged = bool(originals) and await can_see_redacted(session, reader, conversation.project_id)
    out: dict[uuid.UUID, RevisionText] = {}
    for row in rows:
        original = originals.get(row.id)
        if original is not None and privileged:
            out[row.id] = RevisionText(original.old_text, original.new_text, original.details, True)
        else:
            out[row.id] = RevisionText(row.old_text, row.new_text, row.details, original is not None)
    return out


async def has_redactions(session: AsyncSession, conversation_id: int) -> bool:
    """Whether the conversation has any redaction (a meeting's recording is then for privileged readers only)."""
    found = await session.scalar(
        select(PassageRedaction.id).where(PassageRedaction.conversation_id == conversation_id).limit(1)
    )
    return found is not None


async def has_purged_redactions(session: AsyncSession, conversation_id: int) -> bool:
    """Whether a redaction of the conversation was purged: its words are gone, so no import may bring them back."""
    found = await session.scalar(
        select(PassageRedaction.id)
        .where(PassageRedaction.conversation_id == conversation_id, PassageRedaction.purged_at.is_not(None))
        .limit(1)
    )
    return found is not None


async def redacted_numbers(session: AsyncSession, conversation: Conversation) -> set[int]:
    """The passage numbers the conversation's redactions name (an undone redaction is gone, so not its number)."""
    rows = await session.scalars(
        select(PassageRedaction.passage_number)
        .where(PassageRedaction.kind == conversation.kind, PassageRedaction.conversation_id == conversation.id)
        .distinct()
    )
    return set(rows)


async def redacted_among(
    session: AsyncSession, conversation: Conversation, numbers: Collection[int], *, kept: bool = False
) -> set[int]:
    """Those of the passage *numbers* that a redaction names; *kept*: only one that was not purged yet."""
    if not numbers:
        return set()
    found = await session.scalars(
        select(PassageRedaction.passage_number).where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            PassageRedaction.passage_number.in_(numbers),
            PassageRedaction.purged_at.is_(None) if kept else true(),
        )
    )
    return {number for number in found if number is not None}


async def keeps_hidden_text(session: AsyncSession, conversation: Conversation) -> bool:
    """Whether the conversation has a redaction that was not purged yet."""
    found = await session.scalar(
        select(PassageRedaction.id)
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            PassageRedaction.purged_at.is_(None),
        )
        .limit(1)
    )
    return found is not None


async def number_in_history(session: AsyncSession, conversation: Conversation, number: int) -> bool:
    """Whether passage *number* ever existed in the conversation: some revision row names it."""
    found = await session.scalar(
        select(PassageRevision.id)
        .where(
            *_history(conversation),
            (PassageRevision.passage_number == number) | PassageRevision.details["numbers"].contains([number]),
        )
        .limit(1)
    )
    return found is not None


def _history(conversation: Conversation) -> tuple[Any, ...]:
    """The revision rows of *conversation* (the kind prunes to its partitions)."""
    return PassageRevision.kind == conversation.kind, PassageRevision.conversation_id == conversation.id


async def lineage_groups(session: AsyncSession, conversation: Conversation) -> list[set[int]]:
    """The passage numbers each split and merge of the conversation joined."""
    rows = await session.scalars(
        select(PassageRevision.details["numbers"]).where(
            *_history(conversation), PassageRevision.action.in_(LINEAGE_ACTIONS)
        )
    )
    return [set(numbers or []) for numbers in rows]


async def _lineage(session: AsyncSession, conversation: Conversation, number: int) -> set[int]:
    """*number* and every passage number a split or a merge joined to it, transitively."""
    return grow_lineage(await lineage_groups(session, conversation), number)


async def lineage_of(session: AsyncSession, conversation: Conversation, numbers: Iterable[int]) -> set[int]:
    """*numbers* and every passage number a split or a merge joined to any of them, transitively.

    Core asks it of the numbers a redaction hid, to find quotes copied out of
    any passage that holds (or once held) the same words.
    """
    wanted = set(numbers)
    if not wanted:
        return set()
    groups = await lineage_groups(session, conversation)
    out: set[int] = set()
    for number in sorted(wanted):
        if number not in out:
            out |= grow_lineage(groups, number)
    return out


def grow_lineage(groups: list[set[int]], number: int) -> set[int]:
    """*number* and every number *groups* join to it, transitively."""
    lineage = {number}
    grown = True
    while grown:
        grown = False
        for group in groups:
            if group & lineage and not group <= lineage:
                lineage |= group
                grown = True
    return lineage


def involves(row: PassageRevision, lineage: set[int]) -> bool:
    numbers = set((row.details or {}).get("numbers") or [])
    return row.passage_number in lineage or bool(numbers & lineage)


def _hide(row: PassageRevision) -> None:
    """Replace the text fields of *row* with the placeholder (whole fields) and drop offsets into that text."""
    if row.old_text is not None:
        row.old_text = REDACTED_PLACEHOLDER
    if row.new_text is not None:
        row.new_text = REDACTED_PLACEHOLDER
    if row.details:
        row.details = {
            key: REDACTED_PLACEHOLDER if key in REVISION_TEXT_DETAIL_KEYS and value is not None else value
            for key, value in row.details.items()
            if key not in OFFSET_DETAIL_KEYS
        }


async def _to_hide(session: AsyncSession, conversation: Conversation, number: int) -> list[PassageRevision]:
    """The revision rows of *number*'s lineage that hold text and are not hidden yet, oldest first."""
    where = _history(conversation)
    if policy_for(conversation.kind).reviewable:
        lineage = await _lineage(session, conversation, number)
    else:  # nothing is split or merged, and the history may be long: only the message's own rows
        lineage = {number}
        where = (*where, PassageRevision.passage_number == number)
    rows = await session.scalars(
        select(PassageRevision)
        .outerjoin(
            PassageRevisionOriginal,
            (PassageRevisionOriginal.kind == PassageRevision.kind)
            & (PassageRevisionOriginal.revision_id == PassageRevision.id),
        )
        .where(
            *where,
            PassageRevision.action.in_(TEXT_ACTIONS),
            (PassageRevision.action != "unredact") | PassageRevision.new_text.is_not(None),
            PassageRevisionOriginal.revision_id.is_(None),
        )
        .order_by(PassageRevision.seq)
    )
    return [row for row in rows if involves(row, lineage)]


def _history_time(passage: Passage | None, rows: list[PassageRevision], base: datetime) -> datetime:
    """The time of a redaction and its ``redact`` row: the passage's id, else the newest row it hides, else *base*.

    The rows it hides move into that month too (:func:`_into_month`), so the
    redaction, its originals and the hidden rows go together. Never an older
    month than the passage's: dropping that month under retention would take
    the redaction with it and leave the passage (in a later month) with a
    history that no longer says it was hidden.
    """
    if passage is not None:
        return timestamp_of(passage.id)
    if rows:
        return max(timestamp_of(row.id) for row in rows)
    return base


async def _into_month(session: AsyncSession, rows: list[PassageRevision], at: datetime) -> None:
    """Give each row of *rows* that is not in *at*'s month a new id of that month (its ``seq`` stays)."""
    month = month_of(uuid7_at(at))
    moved = False
    for row in rows:
        if month_of(row.id) != month:
            row.id = uuid7_at(at)
            moved = True
    if moved:
        await session.flush()


def _hide_rows(session: AsyncSession, rows: list[PassageRevision], redaction: PassageRedaction) -> None:
    """Keep the text of *rows* in ``passage_revision_originals`` and put the placeholder in its place."""
    for row in rows:
        session.add(
            PassageRevisionOriginal(
                kind=row.kind,
                revision_id=row.id,
                conversation_id=row.conversation_id,
                redaction_id=redaction.id,
                old_text=row.old_text,
                new_text=row.new_text,
                details=row.details,
            )
        )
        _hide(row)


async def merged_into(session: AsyncSession, conversation: Conversation, number: int) -> int | None:
    """The live passage whose text now holds passage *number*'s, following merges; None when there is none."""
    seen: set[int] = set()
    while number not in seen:
        seen.add(number)
        target = await session.scalar(
            select(PassageRevision.passage_number)
            .where(
                *_history(conversation),
                PassageRevision.action == "merge",
                PassageRevision.details["merged_number"].as_integer() == number,
            )
            .order_by(PassageRevision.seq.desc())
            .limit(1)
        )
        if target is None:
            return None
        live = await session.scalar(
            select(Passage.id).where(
                Passage.kind == conversation.kind, Passage.conversation_id == conversation.id, Passage.number == target
            )
        )
        if live is not None:
            return int(target)
        number = int(target)
    return None


async def shift_spans(session: AsyncSession, conversation: Conversation, number: int, after: int, delta: int) -> None:
    """Move the spans of passage *number*'s redactions that start at or after *after* by *delta* code points.

    Called whenever a redaction or an undo changes the passage's text, so each
    redaction's ``start`` keeps pointing at its own placeholder (an undo looks
    for it there). Text edits do not move them; an undo then falls back to the
    only placeholder of the text.
    """
    if delta == 0:
        return
    await session.execute(
        update(PassageRedaction)
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            PassageRedaction.passage_number == number,
            PassageRedaction.start.is_not(None),
            PassageRedaction.start >= after,
        )
        .values(start=PassageRedaction.start + delta, end=PassageRedaction.end + delta)
        .execution_options(synchronize_session="fetch")
    )


@dataclass(frozen=True, slots=True)
class Span:
    """The hidden span of a passage's text, already widened to whole characters."""

    start: int
    end: int


#: ``details.reason`` of the redaction of a message its source deleted.
REASON_SOURCE_DELETED = "source_deleted"


@dataclass(frozen=True, slots=True)
class Hide:
    """What to hide: *span* of *passage* (all of it when None) and its history; *passage* None: the history only."""

    number: int
    passage: Passage | None = None
    span: Span | None = None
    reason: str | None = None


def _hidden(passage: Passage | None, span: Span | None) -> tuple[int, int, str | None]:
    """The offsets and text a redaction hides: *span* of *passage*, all of it, or nothing without a passage."""
    if passage is None:
        return 0, 0, None
    start, end = (span.start, span.end) if span is not None else (0, len(passage.text))
    return start, end, passage.text[start:end]


async def apply(
    session: AsyncSession,
    conversation: Conversation,
    owner: TranscriptOwner,
    actor: User,
    what: Hide,
) -> PassageRedaction | None:
    """Hide what *what* names, its history and its attachments.

    Nothing is written, and None returned, when there is nothing left to hide:
    no history row of the lineage and no attachment holds text any more and
    the span is only the placeholder (or there is no passage, or the message
    was deleted). A message without words is still marked: its transcript
    may come later, as an edit. So is one hidden before, when *what* has a
    reason. The caller holds the owner's row lock and has checked who may
    redact.
    """
    policy = policy_for(conversation.kind)
    number, passage = what.number, what.passage
    if passage is not None and passage.state == STATE_DELETED:
        return None
    rows = await _to_hide(session, conversation, number)
    start, end, hidden_text = _hidden(passage, what.span)
    attachments = await message_attachments.hide(session, passage) if passage is not None else []
    if not (rows or attachments or what.reason) and hidden_text in (None, REDACTED_PLACEHOLDER):
        return None
    whole = passage is not None and start == 0 and end == len(passage.text)
    details: dict[str, Any] = {"whole": whole, "history_only": passage is None}
    if what.reason is not None:
        details["reason"] = what.reason
    at = _history_time(passage, rows, policy.base_time(owner))
    await _into_month(session, rows, at)
    row = passage_revisions.record(
        session, conversation, actor, "redact", at=at, passage_number=number, details=details
    )
    await session.flush()
    redaction = PassageRedaction(
        kind=conversation.kind,
        id=uuid7_at(timestamp_of(row.id)),
        conversation_id=conversation.id,
        passage_number=number,
        revision_id=row.id,
        attachments=attachments or None,
    )
    if passage is not None:
        if hidden_text:  # the placeholder of an earlier redaction too: undoing that one must find this one
            redaction.start, redaction.end, redaction.text = start, end, hidden_text
        passage.text = passage.text[:start] + REDACTED_PLACEHOLDER + passage.text[end:]
        await shift_spans(session, conversation, number, end, len(REDACTED_PLACEHOLDER) - (end - start))
    session.add(redaction)
    await session.flush()
    _hide_rows(session, rows, redaction)
    details = {**details, "numbers": [number], "redaction_id": str(redaction.id), "hidden_revisions": len(rows)}
    row.details = details
    await policy.audit(
        session,
        owner,
        actor,
        EVENT_TRANSCRIPT_REDACTED,
        {"passage_number": number, "revision_id": str(row.id), **{k: v for k, v in details.items() if k != "numbers"}},
    )
    await session.flush()
    return redaction


def _redaction_out(
    red: PassageRedaction, rev: PassageRevision, people: dict[int, Any], *, privileged: bool
) -> PassageRedactionOut:
    """One redaction as a reader sees it: the span and its text only when *privileged* (none after a purge)."""
    details = rev.details or {}
    return PassageRedactionOut(
        id=red.id,
        passage_number=red.passage_number,
        revision_id=rev.id,
        whole=bool(details.get("whole")),
        history_only=bool(details.get("history_only")),
        reason=details.get("reason"),
        hidden_revisions=int(details.get("hidden_revisions") or 0),
        user=people.get(rev.user_id) if rev.user_id is not None else None,
        created_at=red.created_at,
        purged_at=red.purged_at,
        purged_by=people.get(red.purged_by_id) if red.purged_by_id is not None else None,
        **(_hidden_words(red) if privileged else {}),
    )


def _hidden_words(red: PassageRedaction) -> dict[str, Any]:
    attachments = None if red.attachments is None else [HiddenAttachment(**one) for one in red.attachments]
    return {"start": red.start, "end": red.end, "text": red.text, "attachments": attachments}


async def list_for_reader(
    session: AsyncSession,
    conversation: Conversation,
    reader: User,
    *,
    offset: int = 0,
    limit: int = 50,
    redaction_id: uuid.UUID | None = None,
) -> tuple[list[PassageRedactionOut], int]:
    """A page of the redactions (only *redaction_id*, when given), oldest first; the text for a privileged reader."""
    where: tuple[Any, ...] = (
        PassageRedaction.kind == conversation.kind,
        PassageRedaction.conversation_id == conversation.id,
    )
    if redaction_id is not None:
        where = (*where, PassageRedaction.id == redaction_id)
    total = int(await session.scalar(select(func.count()).select_from(PassageRedaction).where(*where)) or 0)
    rows = (
        await session.execute(
            select(PassageRedaction, PassageRevision)
            .join(
                PassageRevision,
                (PassageRevision.kind == PassageRedaction.kind) & (PassageRevision.id == PassageRedaction.revision_id),
            )
            .where(*where)
            .order_by(PassageRevision.seq)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    privileged = bool(rows) and await can_see_redacted(session, reader, conversation.project_id)
    user_ids = {rev.user_id for _red, rev in rows} | {red.purged_by_id for red, _rev in rows}
    # Who redacted and who purged, named by the history's rule (``People.actors_out``): the same actors.
    people = await ports.people().actors_out(
        session, reader, conversation.project_id, {i for i in user_ids if i is not None}
    )
    items = [_redaction_out(red, rev, people, privileged=privileged) for red, rev in rows]
    return items, total


# ----------------------------------------------------------------------
# Purge
# ----------------------------------------------------------------------


async def find(session: AsyncSession, conversation: Conversation, redaction_id: uuid.UUID) -> PassageRedaction:
    """Redaction *redaction_id* of *conversation*, row-locked; 404 when it has no such redaction."""
    redaction = await session.scalar(
        select(PassageRedaction)
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            PassageRedaction.id == redaction_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if redaction is None:
        raise NotFoundError(_("Redaction not found"))
    return redaction


async def _empty_originals(session: AsyncSession, conversation: Conversation, redaction: PassageRedaction) -> int:
    """Overwrite the kept originals of the lineage's history with what the rows hold; how many were emptied."""
    lineage = await _lineage(session, conversation, redaction.passage_number)
    found = await session.execute(
        select(PassageRevisionOriginal, PassageRevision)
        .join(
            PassageRevision,
            (PassageRevision.kind == PassageRevisionOriginal.kind)
            & (PassageRevision.id == PassageRevisionOriginal.revision_id),
        )
        .where(
            PassageRevisionOriginal.kind == conversation.kind,
            PassageRevisionOriginal.conversation_id == conversation.id,
        )
        .execution_options(populate_existing=True)
    )
    emptied = 0
    for original, row in found.all():
        if original.redaction_id != redaction.id and not involves(row, lineage):
            continue
        original.old_text, original.new_text = row.old_text, row.new_text
        original.details = dict(row.details) if row.details is not None else None
        emptied += 1
    return emptied


async def purge(
    session: AsyncSession,
    conversation: Conversation,
    owner: TranscriptOwner,
    actor: User,
    redaction: PassageRedaction,
) -> bool:
    """Delete what *redaction* hid, for good; see the module docstring. False when it was purged already.

    The caller holds the meeting's row lock and has checked that *actor* may purge.
    """
    if redaction.purged_at is not None:
        return False
    emptied = await _empty_originals(session, conversation, redaction)
    redaction.start = redaction.end = redaction.text = redaction.attachments = None
    redaction.purged_at = datetime.now(UTC)
    redaction.purged_by_id = actor.id
    marker = await session.get(PassageRevision, (redaction.kind, redaction.revision_id))
    if marker is not None:
        marker.details = {**(marker.details or {}), "purged": True}
    await policy_for(conversation.kind).audit(
        session,
        owner,
        actor,
        EVENT_TRANSCRIPT_REDACTION_PURGED,
        {
            "passage_number": redaction.passage_number,
            "redaction_id": str(redaction.id),
            "revision_id": str(redaction.revision_id),
            "purged_revisions": emptied,
        },
    )
    await session.flush()
    await passage_hooks.purged(session, conversation.id)
    return True


async def forget_deleted(session: AsyncSession, conversation: Conversation, number: int, actor: User) -> None:
    """Chat message *number* was deleted by *actor*: no history row, original or redaction keeps a word of it.

    A chat message has no lineage: nothing is split from it or merged into
    it. Its redactions stay as emptied rows, purged by *actor*, so the
    history still says that and by whom something was hidden. The caller
    holds the conversation's row lock and audits the delete.
    """
    unsynced = {"synchronize_session": False}
    mine = (*_history(conversation), PassageRevision.passage_number == number)
    ids = select(PassageRevision.id).where(*mine)
    await session.execute(
        delete(PassageRevisionOriginal)
        .where(PassageRevisionOriginal.kind == conversation.kind, PassageRevisionOriginal.revision_id.in_(ids))
        .execution_options(**unsynced)
    )
    purged = await session.scalars(
        update(PassageRedaction)
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            PassageRedaction.passage_number == number,
            PassageRedaction.purged_at.is_(None),
        )
        .values(start=None, end=None, text=None, attachments=None, purged_at=func.now(), purged_by_id=actor.id)
        .returning(PassageRedaction.revision_id)
        .execution_options(**unsynced)
    )
    for revision_id in purged.all():
        marker = await session.get(PassageRevision, (conversation.kind, revision_id))
        if marker is not None:
            marker.details = {**(marker.details or {}), "purged": True}
    await session.flush()
    await session.execute(
        update(PassageRevision)
        .where(*mine)
        .values(
            old_text=case((PassageRevision.old_text.is_not(None), DELETED_PLACEHOLDER)),
            new_text=case((PassageRevision.new_text.is_not(None), DELETED_PLACEHOLDER)),
        )
        .execution_options(**unsynced)
    )
