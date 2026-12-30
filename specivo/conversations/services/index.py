"""The search index of conversations: chunks that follow every change of the passages, in its transaction.

:func:`follow` is called with the passages a change touched (new, edited,
hidden, moved to another speaker or thread, deleted), under the
conversation's row lock. It finds the chunks that cover them and those of
their neighbours, cuts the passages of all of these again
(:mod:`~specivo.conversations.services.chunking`), goes on into the chunks
after them for as long as the new cuts fall elsewhere than the stored ones,
and replaces the chunks that came out differently: the index is then what
cutting the whole conversation again would make it. Deleting a chunk deletes its embeddings (``ON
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
    BigInteger,
    ColumnElement,
    CursorResult,
    String,
    bindparam,
    delete,
    func,
    insert,
    literal,
    or_,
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
from specivo.conversations.models.passage import ERASED_PLACEHOLDER, STATE_LIVE, Passage, Speaker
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


def _has_words(passage: Any, kind: str) -> ColumnElement[bool]:
    """Whether the passage says anything the index reads: a photo or an erased message separates no turn."""
    words: ColumnElement[bool] = passage.text.not_in(("", ERASED_PLACEHOLDER))
    if kind == KIND_MEETING:
        return words
    file = aliased(PassageAttachment)
    texts = select(file.passage_id).where(file.kind == kind, file.passage_id == passage.id, file.text != "")
    return or_(words, texts.exists())


@dataclass(frozen=True, slots=True)
class _Place:
    """A passage in a thread, and the live passages with words right before and after that place."""

    id: uuid.UUID
    #: The thread the passage is in now; *before* and *after* are of the one asked for.
    thread_id: int | None
    before: uuid.UUID | None
    after: uuid.UUID | None


async def _places(
    session: AsyncSession, conversation: Conversation, ids: Collection[uuid.UUID], *left: int | None
) -> list[_Place]:
    """Where each passage of *ids* that is still stored stands in its thread (or stood in the one it *left*).

    Also a deleted one: what it kept apart may now be one turn. Only neighbours that
    could be of the same turn: of the same months, and in a chat no further than the pause.
    """
    touched = aliased(Passage)
    thread: Any = literal(left[0], BigInteger) if left else touched.thread_id

    def beside(*, before: bool) -> Any:
        other = aliased(Passage)
        where = [
            other.kind == conversation.kind,
            other.conversation_id == conversation.id,
            other.state == STATE_LIVE,
            other.thread_id.is_not_distinct_from(thread),
            *_within(other.id, ids),
            _has_words(other, conversation.kind),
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
        select(touched.id, touched.thread_id, beside(before=True), beside(before=False)).where(
            touched.kind == conversation.kind,
            touched.conversation_id == conversation.id,
            *_within(touched.id, ids),
            values_in(touched.id, ids),
        )
    )
    return [_Place(*row) for row in rows]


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
                Passage.text != ERASED_PLACEHOLDER,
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
                *_within(PassageAttachment.passage_id, ids[begin : begin + _READ_BATCH]),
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


#: A passage as part of a thread: the one it is in, or the one it was moved out of.
_Node = tuple[int | None, uuid.UUID]


class _Groups:
    """Passages that are, or were, right next to each other in a thread, joined into runs (union-find)."""

    def __init__(self) -> None:
        self._parent: dict[_Node, _Node] = {}

    def find(self, one: _Node) -> _Node:
        root = one
        while self._parent.setdefault(root, root) != root:
            root = self._parent[root]
        while self._parent[one] != root:
            self._parent[one], one = root, self._parent[one]
        return root

    def join(self, thread_id: int | None, run: Iterable[uuid.UUID | None]) -> None:
        present = [(thread_id, one) for one in run if one is not None]
        for one in present:
            self._parent[self.find(one)] = self.find(present[0])

    def joined(self, thread_id: int | None, one: uuid.UUID, other: uuid.UUID) -> bool:
        return self.find((thread_id, one)) == self.find((thread_id, other))


class _Affected:
    """The stored chunks a change may alter, and the passages to cut again instead.

    Starts as the turns around the passages touched, and grows forward
    (:meth:`grow`): the cut of a long turn is made from its beginning, so
    other sizes at one place move the cuts after it, until one falls where a
    stored chunk begins. Nothing before the first chunk taken changes.
    """

    def __init__(self, session: AsyncSession, conversation: Conversation, without: Collection[uuid.UUID]) -> None:
        self._session = session
        self._conversation = conversation
        self._without = without
        self._known: set[uuid.UUID] = set()
        self._groups = _Groups()
        #: The piece after the end of a run, once read; None when no turn goes on there.
        self._next: dict[uuid.UUID, Piece | None] = {}
        self.old: dict[uuid.UUID, _Stored] = {}

    async def start(self, touched: Collection[uuid.UUID]) -> None:
        places = await _places(self._session, self._conversation, touched)
        for place in places:
            self._groups.join(place.thread_id, (place.before, place.id, place.after))
        await self._take({*touched, *_beside(places)})
        # What a passage moved out of its thread kept apart there may now be one turn.
        now = {place.id: place.thread_id for place in places}
        left: dict[int | None, set[uuid.UUID]] = defaultdict(set)
        for stored in self.old.values():
            thread_id = stored.chunk.thread_id
            left[thread_id].update(one for one in stored.chunk.passage_ids if now.get(one, thread_id) != thread_id)
        for thread_id, moved in left.items():
            if moved:
                places = await _places(self._session, self._conversation, moved, thread_id)
                for place in places:
                    self._groups.join(thread_id, (place.before, place.id, place.after))
                await self._take(_beside(places))

    async def _take(self, ids: Collection[uuid.UUID]) -> None:
        """Take in the passages *ids* and the chunks that hold them."""
        fresh = set(ids) - self._known
        if not fresh:
            return
        self._known |= fresh
        for stored in await _covering(self._session, self._conversation, fresh):
            self.old[stored.id] = stored
            self._groups.join(stored.chunk.thread_id, stored.chunk.passage_ids)
            self._known.update(stored.chunk.passage_ids)

    async def runs(self) -> list[list[Piece]]:
        """The passages to cut again, in runs. Two not known to touch are never one: something may lie between them."""
        wanted = self._known.difference(self._without)
        if not wanted:
            return []
        conditions = (*_within(Passage.id, wanted), values_in(Passage.id, wanted))
        runs: dict[_Node, list[Piece]] = defaultdict(list)
        for piece in await _pieces(self._session, self._conversation, *conditions):
            if piece.text:
                runs[self._groups.find((piece.thread_id, piece.id))].append(piece)
        return list(runs.values())

    async def grow(self, runs: Sequence[list[Piece]]) -> bool:
        """Take in the chunks whose first words now belong to the last chunk of one of *runs*; False when none do."""
        await self._read_next([run[-1] for run in runs])
        fresh = set()
        grown = False
        for run in runs:
            end, piece = run[-1], self._next[run[-1].id]
            if piece is None or self._groups.joined(end.thread_id, end.id, piece.id):
                continue
            if piece.id in self._known or _goes_on(self._conversation, run, piece):
                self._groups.join(end.thread_id, (end.id, piece.id))
                fresh.add(piece.id)
                grown = True
        await self._take(fresh)
        return grown

    async def _read_next(self, ends: Sequence[Piece]) -> None:
        ids = {end.id for end in ends if end.id not in self._next}
        if not ids:
            return
        after = {
            place.id: place.after
            for place in await _places(self._session, self._conversation, ids)
            if place.after is not None and place.after not in self._without
        }
        found = {}
        if after:
            wanted = set(after.values())
            conditions = (*_within(Passage.id, wanted), values_in(Passage.id, wanted))
            found = {piece.id: piece for piece in await _pieces(self._session, self._conversation, *conditions)}
        self._next.update({one: found.get(after[one]) if one in after else None for one in ids})


def _beside(places: Iterable[_Place]) -> set[uuid.UUID]:
    return {one for place in places for one in (place.before, place.after) if one is not None}


def _goes_on(conversation: Conversation, run: Sequence[Piece], piece: Piece) -> bool:
    """Whether *piece*, which follows *run*, belongs to the run's last chunk."""
    return _cut(conversation, [*run, piece])[-1].passage_ids[0] != piece.id


async def follow(
    session: AsyncSession,
    conversation: Conversation,
    touched: Collection[uuid.UUID],
    *,
    without: Collection[uuid.UUID] = (),
) -> None:
    """Bring the chunks around the passages *touched* in line with what these say now; see the module docstring.

    *without*: passages that are left out whatever they say (:func:`remove`).
    Of a passage whose row is gone only its own chunks are known: the caller
    also names those it stood between.
    """
    if not touched:
        return
    affected = _Affected(session, conversation, without)
    await affected.start(touched)
    runs = await affected.runs()
    while await affected.grow(runs):
        runs = await affected.runs()
    new = [chunk for run in runs for chunk in _cut(conversation, run)]
    await _replace(session, conversation, list(affected.old.values()), new)


async def close_gap(session: AsyncSession, conversation: Conversation, position: int) -> None:
    """A passage of a transcript was deleted, and what followed it stands at its *position* now.

    What it kept apart may be one turn, which :func:`follow` cannot see from a row that is gone.
    """
    beside = await session.scalars(
        select(Passage.id).where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            Passage.position.in_((position - 1, position)),
        )
    )
    await follow(session, conversation, set(beside))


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
        # Read by conversation first: the ends alone could walk the ids of every other conversation.
        mine = (
            select(model.id)
            .where(model.kind == conversation.kind, model.conversation_id == conversation.id)
            .cte("mine")
            .prefix_with("MATERIALIZED")
        )
        first, last_one = (
            select(mine.c.id).order_by(o).limit(1).scalar_subquery() for o in (mine.c.id.asc(), mine.c.id.desc())
        )
        ends += [one for one in (await session.execute(select(first, last_one))).one() if one is not None]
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
    findable. Call it in the transaction that removes the passages, because a
    passage that stays live is indexed again by the next change next to it;
    before they are removed, so the turns they stood between can be joined
    (after it their text goes all the same). The conversations are locked
    here, in id order, until the transaction ends: no change under way can put
    the text back. A caller that holds other locks takes these first
    (``conversation_service.lock_many``).
    """
    if isinstance(what, Messages):
        return await _remove_messages(session, what)
    if isinstance(what, SpokenBy):
        where = [values_in(PassageChunk.speaker_id, what.speaker_ids)]
        concerned = select(Speaker.conversation_id).where(values_in(Speaker.id, what.speaker_ids))
    else:
        lower, upper = month_bounds(what.month.replace(day=1))
        where = [PassageChunk.kind == what.kind, PassageChunk.id >= lower, PassageChunk.id < upper]
        concerned = select(PassageChunk.conversation_id).where(*where)
    await _locked(session, set(await session.scalars(concerned.distinct())))
    result = await session.execute(delete(PassageChunk).where(*where).execution_options(synchronize_session=False))
    return int(cast("CursorResult[object]", result).rowcount or 0)


async def _locked(session: AsyncSession, ids: set[int]) -> list[Conversation]:
    from specivo.conversations.services.conversation_service import lock_many  # it imports this module

    return await lock_many(session, ids)


async def _remove_messages(session: AsyncSession, what: Messages) -> int:
    locked = await _locked(session, {what.conversation_id}) if what.passage_ids else []
    if not locked:
        return 0
    conversation = locked[0]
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
    # By conversation, which has an index: a project without any reads nothing.
    mine = select(Conversation.id).where(Conversation.project_id == project_id)
    stmt = select(PassageChunk.kind, PassageChunk.id).where(PassageChunk.conversation_id.in_(mine))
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
    "close_gap",
    "follow",
    "rebuild",
    "reindex_language",
    "remove",
    "shift_times",
    "unindexed",
]
