"""The vector tables: chunk embeddings and document vectors, one list partition per embedding model.

Only :mod:`specivo.search.vectors` may import this module (an import-linter
contract); everything else reaches the vectors through that module's
functions. ``specivo.models`` imports it to register the tables with the
metadata, without re-exporting the classes.

Both tables are ``PARTITION BY LIST (model_id)``. The partitions, and the
HNSW index of each (on the vector cast to the model's size), are created by
``specivo.search.vectors.ensure_model_storage`` and dropped by
``retire_model_storage``; Alembic does not compare them. Vectors are untyped
``halfvec``: half the size of ``vector``, any size per model.

The primary keys lead with the row's own id (the chunk, the search source), so
they serve the cascades from ``search_chunks`` and ``search_sources`` and the
lookups by chunk. The ``model_id`` foreign key needs no index of its own: it is
the partition key, and a model's rows are all of its partition.
"""

from __future__ import annotations

from datetime import datetime

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import BigInteger, DateTime, FetchedValue, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin


class ChunkEmbedding(Base, TimestampMixin):
    """The embedding of one search chunk by one model.

    ``project_id`` is a copy of the chunk's, always derived from it: the
    ``trg_chunk_embeddings_project`` triggers set it from the chunk on insert
    and on any update of it (whatever is written is replaced), reading the
    chunk ``FOR SHARE`` so a write racing a move takes the moved project, and
    ``trg_search_chunks_embedding_project`` moves it with the chunk (migration
    0147). Semantic search filters the index scan by it; it is a prefilter
    only, every hit is still checked against its live owner.
    """

    __tablename__ = "chunk_embeddings"
    __table_args__ = (
        # The exact ranking of a reader with few chunks, and the capped count that chooses it.
        Index("ix_chunk_embeddings_project_id", "project_id"),
        {"postgresql_partition_by": "LIST (model_id)"},
    )

    chunk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("search_chunks.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("embedding_models.id", ondelete="CASCADE"), primary_key=True
    )
    project_id: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    embedding = mapped_column(HALFVEC(), nullable=False)

    def __repr__(self) -> str:
        return f"<ChunkEmbedding chunk_id={self.chunk_id} model_id={self.model_id}>"


class EntityVector(Base):
    """The document vector of one issue or wiki page for one model: the mean of its chunk embeddings.

    ``project_id`` and ``source_type`` are copies of the search source's, kept
    in step by the writers (``specivo.search.vectors``), so neighbour queries
    filter on the row itself.
    """

    __tablename__ = "entity_vectors"
    __table_args__ = (
        # Neighbours of an item: the same project and kind, within the model's partition.
        Index("ix_entity_vectors_project_type", "project_id", "source_type"),
        {"postgresql_partition_by": "LIST (model_id)"},
    )

    search_source_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("search_sources.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("embedding_models.id", ondelete="CASCADE"), primary_key=True
    )
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_type: Mapped[str] = mapped_column(String(30), nullable=False)
    vector = mapped_column(HALFVEC(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"<EntityVector source={self.search_source_id} model={self.model_id}>"
