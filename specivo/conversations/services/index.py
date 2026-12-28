"""The search index of conversations: chunks that follow every change of the passages, in its transaction.

:func:`follow` is called with the passages a change touched (new, edited,
hidden, moved to another speaker or thread, deleted), under the
conversation's row lock. It finds the chunks that cover them and those of
their neighbours, cuts the passages of all of these again
(:mod:`~specivo.conversations.services.chunking`), and replaces the chunks
that came out differently. Deleting a chunk deletes its embeddings (``ON
DELETE CASCADE``), so when the transaction of a redaction or deletion
commits, no text and no vector of the old words is left. A chunk is never
rewritten: other words are another row with another id, and a late embedding
of the old one finds nothing to belong to.

- :func:`rebuild` cuts a whole conversation again, month by month, and
  changes only what differs: after an import, and for the backfill
  (``conversations.search_index_version`` says which rules it was cut by).
- :func:`remove` takes messages, a person's words or a month out of the
  index: for retention and erasure.
- :func:`shift_times` moves the times with those of a rescheduled meeting.

Only ``passages.text`` and the texts of its attachments are read, never the
history or what a redaction hid. A deleted passage has no text here. New
chunks are queued for embedding once the transaction commits
(:mod:`~specivo.conversations.services.vector_store`).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    String,
    bindparam,
    delete,
    func,
    insert,
    literal,
    select,
    tuple_,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import ARRAY, REGCONFIG, UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.conversations import ports
from specivo.conversations.ids import add_months, month_bounds, month_lower_bound, month_of, timestamp_of, uuid7_at
from specivo.conversations.models.conversation import KIND_MEETING, SEARCH_INDEX_VERSION, Conversation
from specivo.conversations.models.message import PassageAttachment
from specivo.conversations.models.passage import STATE_LIVE, Passage
from specivo.conversations.models.search import PassageChunk
from specivo.conversations.services import chunking, vector_store
from specivo.conversations.services.chunking import Chunk, Piece
from specivo.core.sql_ids import values_in

#: Months of a conversation are read this many passages at a time.
_READ_BATCH = 5000


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Stored:
    id: uuid.UUID
    chunk: Chunk


_CHUNK = (
    PassageChunk.id,
    PassageChunk.passage_ids,
    PassageChunk.first_number,
    PassageChunk.last_number,
    PassageChunk.thread_id,
    PassageChunk.speaker_id,
    PassageChunk.occurred_from,
    PassageChunk.occurred_to,
    PassageChunk.start_ms,
    PassageChunk.content,
)
_PIECE = (
    Passage.id,
    Passage.number,
    Passage.thread_id,
    Passage.speaker_id,
    Passage.occurred_at,
    Passage.start_ms,
    Passage.text,
)


def _within(column: Any, ids: Iterable[uuid.UUID]) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """*column* is in the months of *ids*: a chunk is stored in the month of its passages, so no other is read."""
    months = [month_of(one) for one in (min(ids), max(ids))]
    return column >= month_lower_bound(months[0]), column < month_bounds(months[1])[1]


async def _stored(session: AsyncSession, *conditions: Any) -> list[_Stored]:
    rows = await session.execute(select(*_CHUNK).where(*conditions))
    return [_Stored(row[0], Chunk(tuple(row[1]), *list(row)[2:])) for row in rows]


async def _covering(session: AsyncSession, conversation: Conversation, ids: Collection[uuid.UUID]) -> list[_Stored]:
    """The chunks that hold any of *ids*."""
    where = [
        PassageChunk.kind == conversation.kind,
        PassageChunk.conversation_id == conversation.id,
        *_within(PassageChunk.id, ids),
        PassageChunk.passage_ids.overlap(bindparam(None, sorted(ids), type_=ARRAY(UUID(as_uuid=True)))),
    ]
    if conversation.kind != KIND_MEETING:
        # A message's id says when it was sent, and a turn is short: only the chunks around it can hold it.
        where += [
            PassageChunk.occurred_from >= timestamp_of(min(ids)) - chunking.TURN_MAX,
            PassageChunk.occurred_from <= timestamp_of(max(ids)) + timedelta(milliseconds=1),
        ]
    return await _stored(session, *where)


async def _neighbours(
    session: AsyncSession, conversation: Conversation, ids: Collection[uuid.UUID]
) -> list[tuple[uuid.UUID, uuid.UUID | None, uuid.UUID | None]]:
    """For each passage of *ids* that is still stored, itself and the live ones right before and after it in its thread.

    Also for a deleted one: what it kept apart may now be one turn. Only those that
    could be of the same turn: of the same months, and in a chat no further than the pause.
    """
    touched = aliased(Passage)

    def beside(*, before: bool) -> Any:
        other = aliased(Passage)
        where = [
            other.kind == conversation.kind,
            other.conversation_id == conversation.id,
            other.state == STATE_LIVE,
            other.thread_id.is_not_distinct_from(touched.thread_id),
            *_within(other.id, ids),
        ]
        if conversation.kind == KIND_MEETING:
            where.append(other.position < touched.position if before else other.position > touched.position)
            order: list[Any] = [other.position]
        else:
            mine, theirs = tuple_(touched.occurred_at, touched.number), tuple_(other.occurred_at, other.number)
            near = (
                other.occurred_at >= touched.occurred_at - chunking.PAUSE
                if before
                else other.occurred_at <= touched.occurred_at + chunking.PAUSE
            )
            where += [theirs < mine if before else theirs > mine, near]
            order = [other.occurred_at, other.number]
        return (
            select(other.id)
            .where(*where)
            .order_by(*(column.desc() if before else column.asc() for column in order))
            .limit(1)
            .correlate(touched)
            .scalar_subquery()
        )

    rows = await session.execute(
        select(touched.id, beside(before=True), beside(before=False)).where(
            touched.kind == conversation.kind,
            touched.conversation_id == conversation.id,
            *_within(touched.id, ids),
            values_in(touched.id, ids),
        )
    )
    return [(own, before, after) for own, before, after in rows]


def _reading_order(kind: str) -> tuple[Any, ...]:
    if kind == KIND_MEETING:
        return (Passage.position,)
    return (Passage.thread_id, Passage.occurred_at, Passage.number)


async def _pieces(session: AsyncSession, conversation: Conversation, *conditions: Any) -> list[Piece]:
    """The live passages of the conversation that match, in reading order (a chat's one thread after the other)."""
    rows = (
        await session.execute(
            select(*_PIECE)
            .where(
                Passage.kind == conversation.kind,
                Passage.conversation_id == conversation.id,
                Passage.state == STATE_LIVE,
                *conditions,
            )
            .order_by(*_reading_order(conversation.kind))
        )
    ).all()
    extra = await _attachment_texts(session, conversation, [row[0] for row in rows])
    return [Piece(*row[:6], "\n".join(filter(None, (row[6], *extra.get(row[0], ()))))) for row in rows]


async def _attachment_texts(
    session: AsyncSession, conversation: Conversation, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    found: dict[uuid.UUID, list[str]] = defaultdict(list)
    if conversation.kind == KIND_MEETING:  # a meeting's files are the meeting's, not a passage's
        return found
    for begin in range(0, len(ids), _READ_BATCH):
        rows = await session.execute(
            select(PassageAttachment.passage_id, PassageAttachment.text)
            .where(
                PassageAttachment.kind == conversation.kind,
                values_in(PassageAttachment.passage_id, ids[begin : begin + _READ_BATCH]),
                PassageAttachment.text.is_not(None),
            )
            .order_by(PassageAttachment.passage_id, PassageAttachment.position)
        )
        for passage_id, words in rows:
            found[passage_id].append(words or "")
    return found


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


async def _replace(
    session: AsyncSession, conversation: Conversation, old: Sequence[_Stored], new: Sequence[Chunk]
) -> None:
    """Make the stored chunks *old* the chunks *new*: equal ones stay, with their embeddings."""
    kept: dict[Chunk, list[uuid.UUID]] = defaultdict(list)
    for stored in old:
        kept[stored.chunk].append(stored.id)
    added = [chunk for chunk in new if not (kept.get(chunk) and kept[chunk].pop())]
    await _delete(session, conversation.kind, [one for ids in kept.values() for one in ids])
    await _insert(session, conversation, added)


async def _delete(session: AsyncSession, kind: str, ids: Collection[uuid.UUID]) -> None:
    """Delete chunks; the foreign key deletes their embeddings, of every model, with them."""
    if ids:
        await session.execute(
            delete(PassageChunk)
            .where(PassageChunk.kind == kind, *_within(PassageChunk.id, ids), values_in(PassageChunk.id, ids))
            .execution_options(synchronize_session=False)
        )


async def _insert(session: AsyncSession, conversation: Conversation, chunks: Sequence[Chunk]) -> None:
    if not chunks:
        return
    language = await ports.facts().search_config(session, conversation.project_id)
    rows = [
        {
            "id": uuid7_at(timestamp_of(chunk.passage_ids[0])),
            "passage_ids": list(chunk.passage_ids),
            **{name: getattr(chunk, name) for name in _COPIED},
        }
        for chunk in chunks
    ]
    table = PassageChunk.__table__
    stmt = insert(PassageChunk).values(
        kind=conversation.kind,
        conversation_id=conversation.id,
        project_id=conversation.project_id,
        search_vector=search_vector_sql(language, bindparam("content", type_=table.c.content.type)),
        **{name: bindparam(name, type_=table.c[name].type) for name in rows[0]},
    )
    await session.execute(stmt, rows)
    vector_store.queue(session, conversation.kind, [(row["id"], row["occurred_to"]) for row in rows])


_COPIED = (
    "first_number",
    "last_number",
    "thread_id",
    "speaker_id",
    "occurred_from",
    "occurred_to",
    "start_ms",
    "content",
)


def search_vector_sql(language: str, content: Any) -> ColumnElement[Any]:
    """The full-text vector of *content*, made as core makes its own: the words, and issue keys whole."""
    words = func.to_tsvector(sql_cast(literal(language, String), REGCONFIG), func.specivo_fts_text(content))
    return words.op("||")(func.specivo_fts_identifiers(content))


# ---------------------------------------------------------------------------
# Following a change
# ---------------------------------------------------------------------------


class _Groups:
    """Passages that are, or were, right next to each other, joined into runs (union-find)."""

    def __init__(self) -> None:
        self._parent: dict[uuid.UUID, uuid.UUID] = {}

    def find(self, one: uuid.UUID) -> uuid.UUID:
        root = one
        while self._parent.setdefault(root, root) != root:
            root = self._parent[root]
        while self._parent[one] != root:
            self._parent[one], one = root, self._parent[one]
        return root

    def join(self, run: Sequence[uuid.UUID | None]) -> None:
        present = [one for one in run if one is not None]
        for one in present:
            self._parent[self.find(one)] = self.find(present[0])


async def follow(
    session: AsyncSession,
    conversation: Conversation,
    touched: Collection[uuid.UUID],
    *,
    without: Collection[uuid.UUID] = (),
) -> None:
    """Bring the chunks around the passages *touched* in line with what these say now; see the module docstring.

    *without*: passages that are left out whatever they say (:func:`remove`).
    """
    if not touched:
        return
    beside = await _neighbours(session, conversation, touched)
    known = {*touched, *(one for run in beside for one in run if one is not None)}
    old = await _covering(session, conversation, known)
    groups = _Groups()
    for own, before, after in beside:
        groups.join((before, own, after))
    for stored in old:
        groups.join(stored.chunk.passage_ids)
        known.update(stored.chunk.passage_ids)
    wanted = known.difference(without)
    pieces = []
    if wanted:
        pieces = await _pieces(session, conversation, *_within(Passage.id, wanted), values_in(Passage.id, wanted))
    # Two runs that are not known to touch are never joined: something may lie between them.
    runs: dict[tuple[uuid.UUID, int | None], list[Piece]] = defaultdict(list)
    for piece in pieces:
        runs[groups.find(piece.id), piece.thread_id].append(piece)
    new = [chunk for run in runs.values() for chunk in _cut(conversation, run)]
    await _replace(session, conversation, old, new)


def _cut(conversation: Conversation, pieces: Sequence[Piece]) -> list[Chunk]:
    return chunking.cut(pieces, pauses=conversation.kind != KIND_MEETING)


async def rebuild(session: AsyncSession, conversation: Conversation) -> None:
    """Cut the whole conversation again; only the chunks that come out differently are replaced.

    The caller holds the conversation's row lock.
    """
    for month in await _months(session, conversation):
        lower, upper = month_bounds(month)
        old = await _stored(
            session,
            PassageChunk.kind == conversation.kind,
            PassageChunk.conversation_id == conversation.id,
            PassageChunk.id >= lower,
            PassageChunk.id < upper,
        )
        pieces = await _pieces(session, conversation, Passage.id >= lower, Passage.id < upper)
        await _replace(session, conversation, old, _cut(conversation, pieces))
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation.id)
        .values(search_index_version=SEARCH_INDEX_VERSION, updated_at=Conversation.updated_at)
        .execution_options(synchronize_session=False)
    )


async def clear(session: AsyncSession, conversation: Conversation) -> None:
    """Delete every chunk of the conversation: all of its passages go (a replace import)."""
    await session.execute(
        delete(PassageChunk)
        .where(PassageChunk.kind == conversation.kind, PassageChunk.conversation_id == conversation.id)
        .execution_options(synchronize_session=False)
    )


async def _months(session: AsyncSession, conversation: Conversation) -> list[date]:
    """Every month from the first to the last one that holds a passage or a chunk of the conversation."""
    ends: list[uuid.UUID] = []
    for model in (Passage, PassageChunk):
        mine = select(model.id).where(model.kind == conversation.kind, model.conversation_id == conversation.id)
        for order in (model.id.asc(), model.id.desc()):
            found = await session.scalar(mine.order_by(order).limit(1))
            ends += [found] if found is not None else []
    if not ends:
        return []
    months, last = [month_of(min(ends))], month_of(max(ends))
    while months[-1] < last:
        months.append(add_months(months[-1], 1))
    return months


async def shift_times(session: AsyncSession, kind: str, conversation_id: int, delta: timedelta) -> None:
    """Move the times of the conversation's chunks by *delta*, as those of its passages moved; ids stay."""
    await session.execute(
        update(PassageChunk)
        .where(PassageChunk.kind == kind, PassageChunk.conversation_id == conversation_id)
        .values(occurred_from=PassageChunk.occurred_from + delta, occurred_to=PassageChunk.occurred_to + delta)
        .execution_options(synchronize_session=False)
    )


# ---------------------------------------------------------------------------
# Taking text out
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Messages:
    """Messages (passages) of one conversation, by id."""

    conversation_id: int
    passage_ids: frozenset[uuid.UUID]


@dataclass(frozen=True, slots=True)
class SpokenBy:
    """Everything the speakers said: one person's words, by the speakers they are in their conversations."""

    speaker_ids: frozenset[int]


@dataclass(frozen=True, slots=True)
class Month:
    """A month of a kind, by the month its passages are stored in."""

    kind: str
    month: date


async def remove(session: AsyncSession, what: Messages | SpokenBy | Month) -> int:
    """Take the text of *what* out of the index, with its embeddings, in the caller's transaction.

    How many chunks went. What other messages of the same turn say stays
    findable. Whether or not the passages themselves are gone already: call it
    before or after they are, but in the same transaction, because a passage
    that stays live is indexed again by the next change next to it. For
    :class:`Messages` the caller holds the conversation's row lock.
    """
    if isinstance(what, Messages):
        return await _remove_messages(session, what)
    if isinstance(what, SpokenBy):
        where = [values_in(PassageChunk.speaker_id, what.speaker_ids)]
    else:
        lower, upper = month_bounds(what.month.replace(day=1))
        where = [PassageChunk.kind == what.kind, PassageChunk.id >= lower, PassageChunk.id < upper]
    result = await session.execute(delete(PassageChunk).where(*where).execution_options(synchronize_session=False))
    return int(cast("CursorResult[object]", result).rowcount or 0)


async def _remove_messages(session: AsyncSession, what: Messages) -> int:
    conversation = await session.get(Conversation, what.conversation_id)
    if conversation is None or not what.passage_ids:
        return 0
    gone = await _covering(session, conversation, what.passage_ids)
    await follow(session, conversation, what.passage_ids, without=what.passage_ids)
    return len(gone)


# ---------------------------------------------------------------------------
# Backfill and language
# ---------------------------------------------------------------------------


async def unindexed(session: AsyncSession, after: int, limit: int) -> list[int]:
    """The conversations cut by other rules than today's (or never), by id after *after*."""
    rows = await session.scalars(
        select(Conversation.id)
        .where(Conversation.search_index_version != SEARCH_INDEX_VERSION, Conversation.id > after)
        .order_by(Conversation.id)
        .limit(limit)
    )
    return list(rows)


async def reindex_language(
    session: AsyncSession, project_id: int, after: tuple[str, uuid.UUID] | None, limit: int
) -> list[tuple[str, uuid.UUID]]:
    """Make the full-text vectors of the next *limit* chunks of the project again; those done, none at the end.

    After the project's search language changed. The text stays, so the embeddings do.
    """
    key = tuple_(PassageChunk.kind, PassageChunk.id)
    stmt = select(PassageChunk.kind, PassageChunk.id).where(PassageChunk.project_id == project_id)
    if after is not None:
        stmt = stmt.where(key > tuple_(*after))
    rows = (await session.execute(stmt.order_by(PassageChunk.kind, PassageChunk.id).limit(limit))).tuples().all()
    if not rows:
        return []
    language = await ports.facts().search_config(session, project_id)
    for kind in sorted({row[0] for row in rows}):
        ids = [row[1] for row in rows if row[0] == kind]
        await session.execute(
            update(PassageChunk)
            .where(PassageChunk.kind == kind, *_within(PassageChunk.id, ids), values_in(PassageChunk.id, ids))
            .values(search_vector=search_vector_sql(language, PassageChunk.content))
            .execution_options(synchronize_session=False)
        )
    return [(kind, chunk_id) for kind, chunk_id in rows]


__all__ = [
    "Messages",
    "Month",
    "SpokenBy",
    "clear",
    "follow",
    "rebuild",
    "reindex_language",
    "remove",
    "shift_times",
    "unindexed",
]
