"""The chunk diff of a re-index: which stored chunks of a source stay, move, go, and which texts are new.

Pure logic, no database: :mod:`specivo.services.search_index_service` reads
the stored chunks, asks :func:`plan_chunks` and writes the plan.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from operator import attrgetter


def chunk_hash(text: str) -> bytes:
    """SHA-256 of a chunk's UTF-8 text: what ``search_chunks.content_hash`` holds.

    Equal to ``sha256(convert_to(content, 'UTF8'))`` in PostgreSQL.
    """
    return hashlib.sha256(text.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class StoredChunk:
    """A chunk row of a source as the diff needs it: its id, place and content hash.

    ``hash_stored`` is false for a chunk written before hashes were stored, whose
    hash was computed from its text: the plan writes it, so it is not hashed again.
    """

    id: int
    chunk_index: int
    content_hash: bytes
    hash_stored: bool = True


@dataclass(slots=True)
class ChunkPlan:
    """How to turn a source's stored chunks into new ones while writing as little as possible.

    ``kept`` chunks stay as they are (no write at all, unless their hash is
    to be stored: ``rehashed``), ``moved`` ones get a new ``chunk_index`` (an
    update of the chunk row only: content, full-text vector and embeddings
    stay), ``deleted`` ones go with their embeddings, and ``inserted`` ones are
    new rows to embed. ``moved`` and ``rehashed`` are ``(chunk id, chunk_index,
    content hash)``.
    """

    kept: list[int] = field(default_factory=list)
    moved: list[tuple[int, int, bytes]] = field(default_factory=list)
    rehashed: list[tuple[int, int, bytes]] = field(default_factory=list)
    deleted: list[int] = field(default_factory=list)
    inserted: list[tuple[int, str, bytes]] = field(default_factory=list)

    @property
    def updated(self) -> list[tuple[int, int, bytes]]:
        """The chunk rows to update in place: moved ones, and kept ones whose hash was not stored."""
        return self.moved + self.rehashed

    @property
    def content_changed(self) -> bool:
        """Whether the set of chunk texts changed: new chunks to embed, or a document vector to recompute."""
        return bool(self.deleted or self.inserted)


def plan_chunks(stored: Iterable[StoredChunk], chunks: list[str]) -> ChunkPlan:
    """Match *chunks* to the *stored* ones by content hash.

    A stored chunk at the same index with the same hash is kept. Any other
    stored chunk with the hash of a new chunk is reused for it at its new index
    (text inserted early in a page shifts the chunks after it; they move rather
    than being written and embedded again). Each stored chunk is used once, so
    repeated texts match one to one. What is left over is deleted, and the new
    chunks nothing matched are inserted.
    """
    plan = ChunkPlan()
    hashes = [chunk_hash(text) for text in chunks]
    left, unmatched = _keep_in_place(plan, stored, hashes)
    free: dict[bytes, list[StoredChunk]] = {}
    for row in sorted(left, key=attrgetter("chunk_index")):
        free.setdefault(row.content_hash, []).append(row)
    for idx in unmatched:
        candidates = free.get(hashes[idx])
        if candidates:
            plan.moved.append((candidates.pop(0).id, idx, hashes[idx]))
        else:
            plan.inserted.append((idx, chunks[idx], hashes[idx]))
    plan.deleted = sorted(row.id for rows in free.values() for row in rows)
    return plan


def _keep_in_place(
    plan: ChunkPlan, stored: Iterable[StoredChunk], hashes: list[bytes]
) -> tuple[list[StoredChunk], list[int]]:
    """Record the stored chunks already at their place in *plan*; the other stored chunks and the unmatched indexes."""
    at_index = {row.chunk_index: row for row in stored}
    unmatched: list[int] = []
    for idx, digest in enumerate(hashes):
        row = at_index.get(idx)
        if row is not None and row.content_hash == digest:
            plan.kept.append(row.id)
            if not row.hash_stored:
                plan.rehashed.append((row.id, idx, digest))
            del at_index[idx]
        else:
            unmatched.append(idx)
    return list(at_index.values()), unmatched
