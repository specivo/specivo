"""The search index of conversations, in schema ``conv``: chunks of text and their embeddings.

``passage_chunks``
    One turn as it is searched: consecutive passages of one speaker in one
    thread (:mod:`specivo.conversations.services.chunking`). ``content`` is a
    copy of what the passages and their attachments say now, never of their
    history or of what a redaction hid. ``passage_ids`` are the passages it
    covers, in reading order. ``speaker_id`` and ``thread_id`` are copies,
    without foreign keys; everything that decides who may read a chunk (the
    conversation's access, members, client, status) is read from
    ``conversations`` by each search and is not copied here.
``passage_embeddings``
    The vector of a chunk by one embedding model. ``model_id`` is a soft
    reference to a core row; models share a partition, and each has its own
    partial HNSW index on every leaf (:mod:`specivo.conversations.services.vector_store`).

A chunk's id is a UUID v7 of the month its first passage's id is in, and a
chunk never spans two months, so both tables are partitioned like
``passages`` and a month is dropped with all of its text. A chunk is never
updated: a change to a passage replaces the chunks that cover it, and the
embeddings of the old ones go with them (``ON DELETE CASCADE``).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import BigInteger, DateTime, ForeignKeyConstraint, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA
from specivo.conversations.models.passage import LIST_BY_KIND, _conversation_fk
from specivo.models.base import Base


class PassageChunk(Base):
    """One searchable turn; see the module docstring."""

    __tablename__ = "passage_chunks"
    __table_args__ = (
        _conversation_fk("passage_chunks"),
        Index("ix_passage_chunks_conversation_occurred", "conversation_id", "occurred_from"),
        Index("ix_passage_chunks_speaker_id", "speaker_id", postgresql_where=text("speaker_id IS NOT NULL")),
        Index("ix_passage_chunks_search_vector", "search_vector", postgresql_using="gin"),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    speaker_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    passage_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=False)
    first_number: Mapped[int] = mapped_column(Integer, nullable=False)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurred_to: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    start_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # When the chunk was cut, not when its words were said: a fresh one is still waiting for its embedding.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    content: Mapped[str] = mapped_column(Text, nullable=False)
    search_vector: Mapped[str] = mapped_column(TSVECTOR, nullable=False, deferred=True)


class PassageEmbedding(Base):
    """The vector of one chunk by one model; see the module docstring."""

    __tablename__ = "passage_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["kind", "chunk_id"],
            [f"{SCHEMA}.passage_chunks.kind", f"{SCHEMA}.passage_chunks.id"],
            ondelete="CASCADE",
            name="fk_passage_embeddings_chunk",
        ),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    chunk_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    model_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The chunk's, so a scan of the vector index can keep to the projects a reader may search.
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    embedding = mapped_column(HALFVEC(), nullable=False)
