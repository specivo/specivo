"""The chunk diff: which stored chunks a re-index keeps, moves, deletes, and which it inserts.

Pure logic (``chunk_diff.plan_chunks``), no database.
"""

from __future__ import annotations

import hashlib

import pytest

from specivo.services.chunk_diff import StoredChunk, chunk_hash, plan_chunks

pytestmark = pytest.mark.unit


def _stored(*texts: str, first_id: int = 100) -> list[StoredChunk]:
    return [StoredChunk(first_id + idx, idx, chunk_hash(text)) for idx, text in enumerate(texts)]


def test_hash_is_sha256_of_utf8() -> None:
    assert chunk_hash("Sawasdee สวัสดี") == hashlib.sha256("Sawasdee สวัสดี".encode()).digest()


def test_unchanged_chunks_write_nothing() -> None:
    plan = plan_chunks(_stored("a", "b", "c"), ["a", "b", "c"])
    assert plan.kept == [100, 101, 102]
    assert (plan.moved, plan.deleted, plan.inserted) == ([], [], [])
    assert not plan.content_changed


def test_one_changed_chunk_is_replaced_alone() -> None:
    plan = plan_chunks(_stored("a", "b", "c"), ["a", "B", "c"])
    assert plan.kept == [100, 102]
    assert plan.moved == []
    assert plan.deleted == [101]
    assert plan.inserted == [(1, "B", chunk_hash("B"))]
    assert plan.content_changed


def test_insertion_at_the_start_moves_the_rest() -> None:
    plan = plan_chunks(_stored("a", "b", "c"), ["new", "a", "b", "c"])
    assert plan.kept == []
    assert [(i, idx) for i, idx, _h in plan.moved] == [(100, 1), (101, 2), (102, 3)]
    assert plan.deleted == []
    assert [idx for idx, _text, _digest in plan.inserted] == [0]


def test_removed_chunk_is_deleted_and_the_rest_move_up() -> None:
    plan = plan_chunks(_stored("a", "b", "c"), ["a", "c"])
    assert plan.kept == [100]
    assert plan.moved == [(102, 1, chunk_hash("c"))]
    assert plan.deleted == [101]
    assert plan.inserted == []
    assert plan.content_changed


def test_reorder_moves_without_rewriting() -> None:
    plan = plan_chunks(_stored("a", "b", "c"), ["c", "b", "a"])
    assert plan.kept == [101]
    assert sorted((i, idx) for i, idx, _h in plan.moved) == [(100, 2), (102, 0)]
    assert (plan.deleted, plan.inserted) == ([], [])
    # Same texts, other order: no embedding to compute, no document vector to change.
    assert not plan.content_changed


def test_repeated_texts_match_one_to_one() -> None:
    plan = plan_chunks(_stored("x", "x", "y"), ["x", "y", "x", "x"])
    assert plan.kept == [100]
    assert [(i, idx) for i, idx, _h in plan.moved] == [(102, 1), (101, 2)]
    assert [idx for idx, _text, _digest in plan.inserted] == [3]
    assert plan.deleted == []


def test_new_source_inserts_everything() -> None:
    plan = plan_chunks([], ["a", "b"])
    assert [idx for idx, _text, _digest in plan.inserted] == [0, 1]
    assert plan.content_changed


def test_hashes_not_stored_are_written_once() -> None:
    stored = [StoredChunk(100, 0, chunk_hash("a"), hash_stored=False), StoredChunk(101, 1, chunk_hash("b"))]
    stored.append(StoredChunk(102, 2, chunk_hash("c"), hash_stored=False))
    plan = plan_chunks(stored, ["a", "c", "b"])
    assert plan.kept == [100]
    assert plan.rehashed == [(100, 0, chunk_hash("a"))]
    assert sorted(plan.moved) == [(101, 2, chunk_hash("b")), (102, 1, chunk_hash("c"))]
    assert sorted(plan.updated) == sorted(plan.moved + plan.rehashed)
    assert not plan.content_changed


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def first(self):
        return self.value


class _VanishingSourceConnection:
    """The insert finds the source, which another transaction deletes before the lock: then the insert wins."""

    def __init__(self) -> None:
        self.answers = [_Result(None), _Result(None), _Result(7)]
        self.statements = 0

    def execute(self, _statement):
        self.statements += 1
        return self.answers.pop(0)


def test_lock_source_inserts_again_when_the_source_vanished() -> None:
    from specivo.services.search_index_service import _lock_source

    conn = _VanishingSourceConnection()
    assert _lock_source(conn, "wiki_page", 1, 2) == (7, None)  # type: ignore[arg-type]
    assert conn.statements == 3
