"""How the passages of a conversation are cut into searchable chunks. Pure: no database.

A chunk is a turn: consecutive passages of one speaker in one thread, joined
until the chunk size (:data:`~specivo.core.constants.SEARCH_CHUNK_MAX_CHARS`,
the core search's). In a chat a pause of more than :data:`PAUSE` ends a turn
too, and so does a turn that has lasted :data:`TURN_MAX`: a chunk's times then
say where to look for the chunk of a message. A chunk never spans two of the
months its passages are stored in, so dropping a month drops whole chunks.

A passage longer than the chunk size gets chunks of its own. It is cut at
white space where there is some near the end, else between two user-perceived
characters; words are never guessed (a script without spaces is cut between
characters).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from specivo.conversations.ids import month_of
from specivo.conversations.services.transcript_text import BadSplitPointError, safe_split_point
from specivo.core.constants import SEARCH_CHUNK_MAX_CHARS

#: The pause that ends a chat turn.
PAUSE = timedelta(minutes=5)
#: The longest time from the first to the last message of a chat turn.
TURN_MAX = timedelta(hours=1)
_JOIN = "\n"


@dataclass(frozen=True, slots=True)
class Piece:
    """One live passage as the index reads it; ``text`` has its attachments' texts too."""

    id: uuid.UUID
    number: int
    thread_id: int | None
    speaker_id: int | None
    occurred_at: datetime
    start_ms: int | None
    text: str


@dataclass(frozen=True, slots=True)
class Chunk:
    """A chunk to store. Two equal ones hold the same text of the same passages, whatever their ids."""

    passage_ids: tuple[uuid.UUID, ...]
    first_number: int
    last_number: int
    thread_id: int | None
    speaker_id: int | None
    occurred_from: datetime
    occurred_to: datetime
    start_ms: int | None
    content: str


def _chunk(pieces: Sequence[Piece], content: str) -> Chunk:
    first, last = pieces[0], pieces[-1]
    times = [piece.occurred_at for piece in pieces]
    return Chunk(
        passage_ids=tuple(piece.id for piece in pieces),
        first_number=first.number,
        last_number=last.number,
        thread_id=first.thread_id,
        speaker_id=first.speaker_id,
        occurred_from=min(times),
        occurred_to=max(times),
        start_ms=first.start_ms,
        content=content,
    )


def _between_characters(text: str, limit: int) -> int:
    try:
        return safe_split_point(text, limit)
    except BadSplitPointError:  # one endless run of combining marks: any cut is as good
        return limit


def split_text(text: str, limit: int = SEARCH_CHUNK_MAX_CHARS) -> Iterator[str]:
    """*text* in parts of at most *limit* characters; see the module docstring."""
    while len(text) > limit:
        cut = max(text.rfind(" ", limit // 2, limit), text.rfind("\n", limit // 2, limit))
        if cut < 0:
            cut = _between_characters(text, limit)
        part, text = text[:cut].rstrip(), text[cut:].lstrip()
        if part:
            yield part
    if text:
        yield text


def _continues(turn: Sequence[Piece], piece: Piece, month: date, *, pauses: bool) -> bool:
    """Whether *piece* belongs to the turn that *turn* is so far."""
    first, last = turn[0], turn[-1]
    if (piece.speaker_id, piece.thread_id) != (first.speaker_id, first.thread_id) or month_of(piece.id) != month:
        return False
    if not pauses:
        return True
    return piece.occurred_at - last.occurred_at <= PAUSE and piece.occurred_at - first.occurred_at <= TURN_MAX


def cut(pieces: Iterable[Piece], *, pauses: bool, limit: int = SEARCH_CHUNK_MAX_CHARS) -> list[Chunk]:
    """The chunks of *pieces*, which follow each other in reading order; *pauses*: by the rules of a chat."""
    chunks: list[Chunk] = []
    turn: list[Piece] = []
    size = 0

    def close() -> None:
        nonlocal size
        if turn:
            chunks.append(_chunk(turn, _JOIN.join(piece.text for piece in turn)))
        turn.clear()
        size = 0

    for piece in pieces:
        if not piece.text:
            continue
        if len(piece.text) > limit:
            close()
            chunks.extend(_chunk([piece], part) for part in split_text(piece.text, limit))
            continue
        fits = size + len(_JOIN) + len(piece.text) <= limit
        if turn and not (fits and _continues(turn, piece, month_of(turn[0].id), pauses=pauses)):
            close()
        turn.append(piece)
        size += len(piece.text) + (len(_JOIN) if size else 0)
    close()
    return chunks
