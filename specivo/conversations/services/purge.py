"""Taking the words of passages out of this schema for good.

:func:`purge_passages` leaves a passage its row, number, time, thread and
speaker, so links, answers and threads still resolve, and puts a placeholder
in place of its words, whoever reads them. With the words go

- the text of every history row in the passages' *lineage* (the numbers a
  split or a merge joined to them, ``transcript_redaction.lineage_of``): an
  edit, a split or a merge keeps the words of its neighbours in one row, so
  the neighbours' history loses its text too, their passages do not;
- the originals and the texts of the redactions of that lineage. The
  redactions stay as emptied rows, marked as purged: they still say that and
  by whom something was hidden, that the recording is not for everybody
  (``has_redactions``), and that no import may bring words back;
- the attachments' names and texts;
- the excerpts' offsets into the words, and the chunks and vectors of the
  search index around them.

The external ids of chat messages are closed (state ``deleted``): nothing the
source sends later about them is stored. Old row versions, the WAL and backups
are out of reach, as for a purged redaction.

:func:`forget_history` is the part a deleted message needs
(``message_deletion``), and :func:`forget_names` takes a speaker's name out of
the history, which names old and new speakers. The caller holds the
conversation's row lock and audits.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, ScalarSelect, Text, cast, delete, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from specivo.conversations.models.conversation import KIND_CHAT, Conversation, MessageKey
from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.conversations.models.passage import (
    ACTION_IMPORT,
    DELETED_PLACEHOLDER,
    ERASED_PLACEHOLDER,
    REDACTED_PLACEHOLDER,
    REVISION_TEXT_DETAIL_KEYS,
    STATE_DELETED,
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
)
from specivo.conversations.policy import policy_for
from specivo.conversations.services import (
    ingest_hooks,
    message_attachments,
    passage_hooks,
    transcript_redaction,
)
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.conversations.services.transcript_redaction import LINEAGE_ACTIONS, REPLACED_KEY
from specivo.core.sql_ids import id_in, values_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: Keys of a history row's ``details`` that hold a speaker's label.
SPEAKER_DETAIL_KEYS: tuple[str, ...] = ("old_speaker", "new_speaker", "merged_speaker")
#: Stands where words were; no words themselves.
_PLACEHOLDERS = frozenset({DELETED_PLACEHOLDER, ERASED_PLACEHOLDER, REDACTED_PLACEHOLDER})
_UNSYNCED: dict[str, Any] = {"synchronize_session": False}


async def purge_passages(
    session: AsyncSession, conversation: Conversation, numbers: Collection[int], placeholder: str, actor: User
) -> list[int]:
    """Put *placeholder* in place of the words of passages *numbers*, for good; the numbers changed.

    A deleted message is left out: it has no words. One that says *placeholder*
    itself is not: its attachments, its key and its history are still there.
    The history of all *numbers* is cleared, also of those whose passage is gone.
    """
    if not numbers:
        return []
    await forget_history(session, conversation, numbers, placeholder, actor.id)
    passages = await live(session, conversation, numbers)
    lengths = {passage.id: len(passage.text) for passage in passages}
    for passage in passages:
        passage.text, passage.truncated = placeholder, False
        await message_attachments.remove(session, passage)
    await session.flush()
    await _close_keys(session, conversation, [p.external_id for p in passages if p.external_id is not None])
    for passage in passages:
        # For what points at the passage, the whole text was replaced by a placeholder.
        await passage_hooks.on_redact(session, passage.id, 0, lengths[passage.id], len(placeholder))
    await _forget_titles(session, conversation, [passage.number for passage in passages])
    await _follow(session, conversation, passages, actor)
    return [passage.number for passage in passages]


async def live(session: AsyncSession, conversation: Conversation, numbers: Collection[int]) -> list[Passage]:
    """The passages *numbers* that are stored and not deleted, by number."""
    rows = await session.scalars(
        select(Passage)
        .where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            Passage.state != STATE_DELETED,
            values_in(Passage.number, numbers),
        )
        .order_by(Passage.number)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _close_keys(session: AsyncSession, conversation: Conversation, external_ids: Sequence[str]) -> None:
    if external_ids:
        await session.execute(
            update(MessageKey)
            .where(MessageKey.conversation_id == conversation.id, values_in(MessageKey.external_id, external_ids))
            .values(state=STATE_DELETED)
            .execution_options(**_UNSYNCED)
        )


async def _forget_titles(session: AsyncSession, conversation: Conversation, numbers: Collection[int]) -> None:
    """A title somebody gave an excerpt of the passages often repeats their words."""
    if not numbers:
        return
    part = ExcerptPart
    named = await session.execute(
        select(part.excerpt_id, part.passage_number, func.coalesce(part.end_passage_number, part.passage_number))
        .join(Excerpt, Excerpt.id == part.excerpt_id)
        .where(part.conversation_id == conversation.id, Excerpt.title.is_not(None))
    )
    about = {excerpt for excerpt, first, last in named.tuples() if any(first <= n <= last for n in numbers)}
    if about:
        await session.execute(
            update(Excerpt).where(id_in(Excerpt.id, about)).values(title=None).execution_options(**_UNSYNCED)
        )


async def _follow(session: AsyncSession, conversation: Conversation, passages: Sequence[Passage], actor: User) -> None:
    """The search index and what else is derived from the words, in this transaction."""
    if not passages:
        return
    if conversation.kind == KIND_CHAT:
        await ingest_hooks.after_change(session, conversation, [IngestedMessage.of(passage) for passage in passages])
    else:
        await passage_hooks.reindex(session, conversation.id, [passage.id for passage in passages], [], actor)
    await passage_hooks.purged(session, conversation.id)


# ---------------------------------------------------------------------------
# The history
# ---------------------------------------------------------------------------


async def history(
    session: AsyncSession, conversation: Conversation, numbers: Collection[int]
) -> tuple[set[int], list[PassageRevision]]:
    """The lineage of *numbers*, and its history rows."""
    where: list[Any] = [
        PassageRevision.kind == conversation.kind,
        PassageRevision.conversation_id == conversation.id,
    ]
    lineage = set(numbers)
    if policy_for(conversation.kind).reviewable:
        lineage = await transcript_redaction.lineage_of(session, conversation, numbers)
    else:  # nothing is split or merged, and the history may be long: only the messages' own rows
        where.append(values_in(PassageRevision.passage_number, numbers))
    rows = await session.scalars(
        select(PassageRevision).where(*where).order_by(PassageRevision.seq).execution_options(populate_existing=True)
    )
    return lineage, [row for row in rows if transcript_redaction.involves(row, lineage)]


async def purged_before(session: AsyncSession, conversation: Conversation, numbers: Collection[int]) -> set[int]:
    """The passages that share words with *numbers* and had some purged: nobody knows any more what those said."""
    reviewable = policy_for(conversation.kind).reviewable
    lineage = await transcript_redaction.lineage_of(session, conversation, numbers) if reviewable else set(numbers)
    purged = await session.scalars(
        select(PassageRedaction.passage_number).where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            values_in(PassageRedaction.passage_number, lineage),
            PassageRedaction.purged_at.is_not(None),
        )
    )
    found = set(purged)
    return await transcript_redaction.lineage_of(session, conversation, found) if reviewable and found else found


async def forget_history(
    session: AsyncSession, conversation: Conversation, numbers: Collection[int], placeholder: str, purged_by_id: int
) -> None:
    """No history row, original or redaction in the lineage of *numbers* keeps a word."""
    lineage, rows = await history(session, conversation, numbers)
    await _forget_rows(
        session, conversation, rows, values_in(PassageRedaction.passage_number, lineage), placeholder, purged_by_id
    )


async def _forget_rows(
    session: AsyncSession,
    conversation: Conversation,
    rows: Sequence[PassageRevision],
    hidden: ColumnElement[bool],
    placeholder: str,
    purged_by_id: int,
    *,
    replaced: bool = False,
) -> None:
    """The texts of history *rows*, their originals, and the redactions *hidden* selects.

    *replaced*: marks those redactions as emptied by a replacing import, which refuses no later one.
    """
    if rows:
        await session.execute(
            delete(PassageRevisionOriginal)
            .where(
                PassageRevisionOriginal.kind == conversation.kind,
                values_in(PassageRevisionOriginal.revision_id, [row.id for row in rows]),
            )
            .execution_options(**_UNSYNCED)
        )
    purged = await session.scalars(
        update(PassageRedaction)
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            hidden,
            PassageRedaction.purged_at.is_(None),
        )
        .values(start=None, end=None, text=None, attachments=None, purged_at=func.now(), purged_by_id=purged_by_id)
        .returning(PassageRedaction.revision_id)
        .execution_options(**_UNSYNCED)
    )
    markers = set(purged.all())
    for row in rows:
        _forget_text(row, placeholder)
        if row.id in markers:
            row.details = {**(row.details or {}), "purged": True, **({REPLACED_KEY: True} if replaced else {})}
    await session.flush()


def has_text(placeholder: str) -> ColumnElement[bool]:
    """History rows with a text that is not *placeholder*."""
    row = PassageRevision
    details = [row.details[key].astext != placeholder for key in REVISION_TEXT_DETAIL_KEYS]
    return or_(row.old_text != placeholder, row.new_text != placeholder, *details)


def has_hidden(conversation: Conversation) -> ColumnElement[bool]:
    """Passages of the conversation with a redaction whose words are still kept."""
    return exists().where(
        PassageRedaction.kind == conversation.kind,
        PassageRedaction.conversation_id == conversation.id,
        PassageRedaction.passage_number == Passage.number,
        PassageRedaction.purged_at.is_(None),
    )


def _of_replaced(conversation: Conversation) -> tuple[ColumnElement[bool], ...]:
    """The history of the transcripts another one replaced.

    A replacing import deletes the passages at once, and the speakers it does
    not use: nothing says any more who said what these rows hold.
    """
    imports = aliased(PassageRevision)

    def of_last(value: ColumnElement[int] | InstrumentedAttribute[int]) -> ScalarSelect[int]:
        return (
            select(func.max(value))
            .where(
                imports.kind == conversation.kind,
                imports.conversation_id == conversation.id,
                imports.action == ACTION_IMPORT,
                imports.details["mode"].astext == "replace",
            )
            .scalar_subquery()
        )

    row = PassageRevision
    # A later row can be about a replaced passage too: undoing its redaction shows the words again.
    before = row.seq < of_last(imports.seq), row.passage_number < of_last(imports.details["first_number"].as_integer())
    return row.kind == conversation.kind, row.conversation_id == conversation.id, or_(*before)


async def replaced(session: AsyncSession, conversation: Conversation, placeholder: str) -> tuple[int, str]:
    """How many entries of the history of a replaced transcript have text, and a digest of which."""
    if conversation.kind == KIND_CHAT:
        return 0, ""
    seq = PassageRevision.seq
    which = func.string_agg(cast(seq, Text), aggregate_order_by(literal(","), seq))
    stmt = select(func.count(), func.coalesce(func.md5(which), "")).where(
        *_of_replaced(conversation), has_text(placeholder)
    )
    total, digest = (await session.execute(stmt)).one()
    return int(total), str(digest)


async def forget_replaced(
    session: AsyncSession,
    conversation: Conversation,
    labels: Collection[str],
    placeholder: str,
    purged_by_id: int,
    *,
    by_import: bool = False,
) -> None:
    """The history of replaced transcripts keeps no text, and no speaker's name but *labels*, whoever it was.

    *by_import*: because the transcript was replaced, not because a person is erased. An administrator
    may then still import (``transcript_redaction.has_purged_redactions``).
    """
    if conversation.kind == KIND_CHAT:
        return
    found = await session.scalars(
        select(PassageRevision).where(*_of_replaced(conversation)).execution_options(populate_existing=True)
    )
    rows = found.all()
    if not rows:
        return
    await _forget_rows(
        session,
        conversation,
        rows,
        values_in(PassageRedaction.revision_id, [row.id for row in rows]),
        placeholder,
        purged_by_id,
        replaced=by_import,
    )
    for row in rows:
        if row.details:
            row.details = {
                key: placeholder if key in SPEAKER_DETAIL_KEYS and value is not None and value not in labels else value
                for key, value in row.details.items()
            }
    await session.flush()


def _forget_text(row: PassageRevision, placeholder: str) -> None:
    if row.old_text is not None:
        row.old_text = placeholder
    if row.new_text is not None:
        row.new_text = placeholder
    if row.details:
        row.details = {
            key: placeholder if key in REVISION_TEXT_DETAIL_KEYS and value is not None else value
            for key, value in row.details.items()
            if key not in transcript_redaction.OFFSET_DETAIL_KEYS
        }


async def forget_names(session: AsyncSession, conversation: Conversation, names: Iterable[str], instead: str) -> None:
    """Put *instead* wherever the conversation's history gives one of *names* as a speaker's label."""
    wanted = {name for name in names if name}
    if not wanted:
        return
    models: tuple[Any, ...] = (PassageRevision, PassageRevisionOriginal)
    for model in models:
        rows = await session.scalars(
            select(model)
            .where(
                model.kind == conversation.kind,
                model.conversation_id == conversation.id,
                or_(*(values_in(model.details[key].astext, wanted) for key in SPEAKER_DETAIL_KEYS)),
            )
            .execution_options(populate_existing=True)
        )
        for row in rows:
            row.details = {
                key: instead if key in SPEAKER_DETAIL_KEYS and value in wanted else value
                for key, value in (row.details or {}).items()
            }
    await session.flush()


# ---------------------------------------------------------------------------
# What the words were
# ---------------------------------------------------------------------------


async def words_of(session: AsyncSession, conversation: Conversation, numbers: Collection[int]) -> set[str]:
    """Every text passages *numbers* have or had, hidden ones too: to find the copies made of them.

    Read before :func:`purge_passages`, by nobody but the erasure, which
    shows none of it.
    """
    passages = await live(session, conversation, numbers)
    words: set[str | None] = {passage.text for passage in passages}
    files = await message_attachments.by_passage(session, conversation.kind, [passage.id for passage in passages])
    words |= {value for found in files.values() for file in found for value in (file.text, file.filename)}
    lineage, rows = await history(session, conversation, numbers)
    for row in rows:
        words |= _texts(row, numbers)
    if rows:
        originals = await session.scalars(
            select(PassageRevisionOriginal).where(
                PassageRevisionOriginal.kind == conversation.kind,
                values_in(PassageRevisionOriginal.revision_id, [row.id for row in rows]),
            )
        )
        by_id = {row.id: row for row in rows}
        for original in originals:
            words |= _texts(by_id[original.revision_id], numbers, original)
    hidden = await session.scalars(
        select(PassageRedaction)
        .where(
            PassageRedaction.kind == conversation.kind,
            PassageRedaction.conversation_id == conversation.id,
            values_in(PassageRedaction.passage_number, lineage & set(numbers)),
        )
        .order_by(PassageRedaction.created_at.desc(), PassageRedaction.id.desc())
    )
    by_number: dict[int, list[PassageRedaction]] = {}
    for red in hidden:
        by_number.setdefault(red.passage_number, []).append(red)
        words |= {red.text, *(file.get(key) for file in red.attachments or () for key in ("filename", "text"))}
    for passage in passages:
        words |= _without_redactions(passage.text, by_number.get(passage.number, ()))
    return {word for word in words if word and word.strip() and word not in _PLACEHOLDERS}


def _without_redactions(text: str, newest_first: Iterable[PassageRedaction]) -> set[str]:
    """The passage's *text* with what its redactions hid put back, one after the other: a copy may be older.

    ``start`` points at the redaction's own placeholder (``shift_spans``); one an edit moved is left out.
    """
    found, moved = set(), list[tuple[int, int]]()
    for red in newest_first:
        if red.start is None or red.text is None:
            continue
        start = red.start
        for at, delta in moved:
            start += delta if start > at else 0
        if not text.startswith(REDACTED_PLACEHOLDER, start):
            start = red.start  # inside what a later one hid: nothing moved it
        if text.startswith(REDACTED_PLACEHOLDER, start):
            text = text[:start] + red.text + text[start + len(REDACTED_PLACEHOLDER) :]
            moved.append((start, len(red.text) - len(REDACTED_PLACEHOLDER)))
            found.add(text)
    return found


def _texts(
    row: PassageRevision, numbers: Collection[int], held: PassageRevisionOriginal | None = None
) -> set[str | None]:
    """The texts of a history row (or of the original it was hidden from) that say what *numbers* said.

    A split and a merge keep the words of two passages: those of the other
    one can be somebody else's, and are not taken for the person's.
    """
    source = held or row
    details = source.details or {}
    others = [n for n in (row.details or {}).get("numbers") or [] if n != row.passage_number]
    first, second = row.passage_number in numbers, any(n in numbers for n in others)
    joined = {source.old_text if row.action == "split" else source.new_text} if first and second else set()
    mine = {source.new_text if row.action == "split" else source.old_text} if first else set()
    if first and row.action not in LINEAGE_ACTIONS:
        return {source.old_text, source.new_text}
    return joined | mine | ({details.get(key) for key in REVISION_TEXT_DETAIL_KEYS} if second else set())
