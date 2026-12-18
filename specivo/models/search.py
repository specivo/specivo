"""Search models: embedding models, search sources and chunks.

The vectors themselves are in :mod:`specivo.models.vectors`, reached through
:mod:`specivo.search.vectors` only.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from specivo.models.base import Base, TimestampMixin


class EmbeddingModel(Base, TimestampMixin):
    """Registry of embedding models.

    Only the bundled local model (provider ``local``, registered by the seed
    command) is supported; ``mock`` is used by the tests. At most one row is the
    default, enforced by a partial unique index.
    """

    __tablename__ = "embedding_models"
    __table_args__ = (
        Index(
            "uq_embedding_models_single_default",
            "is_default",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)  # local (mock in tests)
    model_name: Mapped[str] = mapped_column(String(200), nullable=False)  # multilingual-e5-small
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)  # 384
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)  # unused: no hosted providers

    # Prefix prepended to text when generating embeddings for indexing.
    # Empty string means no prefix. NULL means "use provider default" (auto-detect).
    passage_prefix: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)

    # Prefix prepended to text when generating embeddings for search queries.
    # Empty string means no prefix. NULL means "use provider default" (auto-detect).
    query_prefix: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)

    def __repr__(self) -> str:
        return f"<EmbeddingModel id={self.id} name={self.name!r} provider={self.provider!r}>"


class ProjectEmbeddingConfig(Base, TimestampMixin):
    """Per-project embedding model selection."""

    __tablename__ = "project_embedding_configs"

    __table_args__ = (UniqueConstraint("project_id", "model_id", name="uq_project_embedding_config"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Led by uq_project_embedding_config (project_id, model_id).
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    model_id: Mapped[int] = mapped_column(ForeignKey("embedding_models.id", ondelete="CASCADE"), nullable=False)

    model: Mapped[EmbeddingModel] = relationship("EmbeddingModel", lazy="raise")

    def __repr__(self) -> str:
        return f"<ProjectEmbeddingConfig project_id={self.project_id} model_id={self.model_id}>"


class SearchSource(Base, TimestampMixin):
    """Source entity tracked for search indexing."""

    __tablename__ = "search_sources"

    __table_args__ = (UniqueConstraint("source_type", "entity_id", name="uq_search_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_type: Mapped[str] = mapped_column(String(30), nullable=False)  # issue, wiki_page, journal
    # BIGINT: a journal source holds a journal id.
    entity_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)

    chunks: Mapped[list[SearchChunk]] = relationship(
        "SearchChunk",
        back_populates="source",
        lazy="raise",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self) -> str:
        return f"<SearchSource id={self.id} type={self.source_type!r} entity={self.entity_id}>"


class SearchChunk(Base, TimestampMixin):
    """A chunk of searchable content (text + optional tsvector)."""

    __tablename__ = "search_chunks"

    __table_args__ = (
        # Deferrable (checked at the end of each statement): re-indexing a source's chunks in one
        # UPDATE can swap or shift indexes (search_index_service._apply_plan). Migration 0153.
        # Being deferrable, it cannot be an ON CONFLICT arbiter or the target of a foreign key.
        UniqueConstraint("source_id", "chunk_index", name="uq_search_chunk", deferrable=True, initially="IMMEDIATE"),
        Index("ix_search_chunks_fts", "search_vector", postgresql_using="gin"),
        # A project's keyword search walks its chunks of one type, newest first.
        Index("ix_search_chunks_type_project_id", "source_type", "project_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Led by uq_search_chunk (source_id, chunk_index).
    source_id: Mapped[int] = mapped_column(ForeignKey("search_sources.id", ondelete="CASCADE"), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # SHA-256 of the UTF-8 content (chunk_diff.chunk_hash): a re-index compares hashes
    # to leave unchanged chunks and their embeddings alone. NULL on chunks written before
    # migration 0153 and by writers that do not set it; the diff then hashes the content.
    content_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # Copies of the source's project and type, so keyword search filters chunks without a
    # join. The trg_search_chunks_search_vector trigger sets both from search_sources on
    # every insert and content update (see migration 0141); whatever is written is replaced.
    project_id: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    source_type: Mapped[str] = mapped_column(String(30), nullable=False, server_default=FetchedValue())
    # Maintained by the trg_search_chunks_search_vector trigger using the
    # per-project FTS language (see migration 0025). Previously a generated
    # column hardcoded to 'english'.
    search_vector = mapped_column(TSVECTOR, nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    source: Mapped[SearchSource] = relationship("SearchSource", back_populates="chunks", lazy="raise")

    def __repr__(self) -> str:
        return f"<SearchChunk id={self.id} source_id={self.source_id} index={self.chunk_index}>"
