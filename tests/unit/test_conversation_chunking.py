"""How passages are cut into search chunks: turns, pauses, threads, months and sizes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from specivo.conversations.ids import uuid7_at
from specivo.conversations.services.chunking import Chunk, Piece, cut, split_text

START = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)


def _piece(number: int, text: str, *, at: datetime | None = None, speaker: int | None = 1, thread: int | None = None):
    moment = at or START + timedelta(seconds=number)
    return Piece(uuid7_at(moment), number, thread, speaker, moment, None, text)


def _numbers(chunks: list[Chunk]) -> list[tuple[int, int]]:
    return [(chunk.first_number, chunk.last_number) for chunk in chunks]


def test_a_turn_is_one_speaker_in_one_thread() -> None:
    pieces = [
        _piece(1, "We can ship"),
        _piece(2, "on Friday."),
        _piece(3, "Good.", speaker=2),
        _piece(4, "And the invoice?"),
        _piece(5, "Sent.", thread=9),
        _piece(6, "Unknown voice", speaker=None),
    ]
    chunks = cut(pieces, pauses=True)
    assert _numbers(chunks) == [(1, 2), (3, 3), (4, 4), (5, 5), (6, 6)]
    first = chunks[0]
    assert first.content == "We can ship\non Friday."
    assert first.passage_ids == (pieces[0].id, pieces[1].id)
    assert (first.occurred_from, first.occurred_to) == (pieces[0].occurred_at, pieces[1].occurred_at)


@pytest.mark.parametrize(("pause", "chunks"), [(300, 1), (301, 2)])
def test_a_pause_of_more_than_five_minutes_ends_a_chat_turn_only(pause: int, chunks: int) -> None:
    pieces = [_piece(1, "One", at=START), _piece(2, "Two", at=START + timedelta(seconds=pause))]
    assert len(cut(pieces, pauses=True)) == chunks
    assert len(cut(pieces, pauses=False)) == 1


def test_a_chat_turn_lasts_an_hour_at_most() -> None:
    pieces = [_piece(n, f"Line {n}", at=START + timedelta(minutes=4 * n)) for n in range(20)]
    chunks = cut(pieces, pauses=True)
    assert len(chunks) == 2
    assert all(chunk.occurred_to - chunk.occurred_from <= timedelta(hours=1) for chunk in chunks)


def test_a_chunk_never_spans_two_months() -> None:
    midnight = datetime(2026, 12, 1, tzinfo=UTC)
    pieces = [_piece(1, "Before", at=midnight - timedelta(seconds=1)), _piece(2, "After", at=midnight)]
    assert _numbers(cut(pieces, pauses=True)) == [(1, 1), (2, 2)]


def test_a_turn_is_closed_before_it_grows_past_the_size() -> None:
    pieces = [_piece(n, "x" * 40) for n in range(1, 6)]
    chunks = cut(pieces, pauses=True, limit=100)
    assert _numbers(chunks) == [(1, 2), (3, 4), (5, 5)]
    assert all(len(chunk.content) <= 100 for chunk in chunks)


def test_a_long_passage_gets_chunks_of_its_own_and_loses_no_word() -> None:
    words = [f"word{n}" for n in range(200)]
    chunks = cut([_piece(1, "Short"), _piece(2, " ".join(words)), _piece(3, "Short too")], pauses=True, limit=100)
    assert chunks[0].content == "Short" and chunks[-1].content == "Short too"
    middle = chunks[1:-1]
    assert {(c.first_number, c.last_number) for c in middle} == {(2, 2)}
    assert " ".join(c.content for c in middle).split() == words


def test_text_without_spaces_is_cut_between_characters() -> None:
    text = "ที่" * 50  # each: a consonant with two marks above it, never cut apart
    parts = list(split_text(text, 40))
    assert "".join(parts) == text
    assert all(len(part) <= 40 and part.startswith("ท") for part in parts)


def test_passages_without_text_are_skipped() -> None:
    assert _numbers(cut([_piece(1, "One"), _piece(2, ""), _piece(3, "Three")], pauses=True)) == [(1, 3)]
