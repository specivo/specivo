"""A project's concepts (curated in its glossary, or extracted by an LLM), their terms, and where they are mentioned.

``entity_concepts``: one row per project and normalised name (``normalized``,
see ``concept_extraction.normalize_name``), so the same feature written two
ways is one concept. ``kind`` is one of :data:`CONCEPT_KINDS`. A concept is
**curated** when ``curated_at`` is set: a person (or an agent) created it in
the glossary or promoted an extracted one; the ``curated_*`` columns record
who, through which key and agent session, and for whom
(``acting_principal``). An archived concept (``archived_at``) is hidden from
the link graph and the default glossary list; its terms stay reserved.

``concept_terms``: the names a concept is known by: exactly one primary term
(its name, ``uq_concept_terms_primary``) and any aliases. A normalised term
belongs to one concept of the project (``uq_concept_terms_project_normalized``),
so extraction resolves a found name through this table first and "SSO" found
by the model attaches to the curated "Single sign-on".

``concept_mentions``: one row per concept and source (an issue, a wiki
page, or a passage of a meeting's transcript), with the passage of the
source that mentions it (a literal excerpt, checked against the text sent),
its span in that text and the model's confidence. Typed foreign keys like
``entity_links``, so deleting the source deletes its mentions. A transcript
passage lives in schema ``conv`` and has no foreign key: its mention names
the passage (``source_passage_id``) and its meeting (``source_meeting_id``,
``ON DELETE CASCADE``), and the passage hooks delete the mentions of a
passage that goes (``meeting_outcome_hooks``). Who may read such a mention is
the meeting's read rule.

``concept_extraction_sources``: per source, the hash of what was last sent to
the model, so only changed sources are extracted again.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

KIND_FEATURE = "feature"
KIND_EXTERNAL_SYSTEM = "external_system"
KIND_DECISION = "decision"
KIND_TERM = "term"
CONCEPT_KINDS: tuple[str, ...] = (KIND_FEATURE, KIND_EXTERNAL_SYSTEM, KIND_DECISION, KIND_TERM)

SOURCE_STATUS_DONE = "done"
SOURCE_STATUS_REJECTED = "rejected"
SOURCE_STATUS_FAILED = "failed"
SOURCE_STATUSES: tuple[str, ...] = (SOURCE_STATUS_DONE, SOURCE_STATUS_REJECTED, SOURCE_STATUS_FAILED)

_ONE_SOURCE = "(source_issue_id IS NOT NULL)::int + (source_wiki_page_id IS NOT NULL)::int = 1"
#: A mention's source: an issue, a page or a passage, and a passage always with its meeting.
MENTION_ONE_SOURCE_SQL = (
    "num_nonnulls(source_issue_id, source_wiki_page_id, source_passage_id) = 1 AND "
    "(source_passage_id IS NULL) = (source_meeting_id IS NULL)"
)
#: The source kind of a mention in a transcript passage.
SOURCE_PASSAGE = "passage"


#: How a curation was made (``provenance.stamp``): a signed-in person, an agent through a key, or unknown.
CURATED_ORIGINS: tuple[str, ...] = ("person", "agent", "unknown")


def _partial(column: str) -> Index:
    return Index(f"ix_entity_concepts_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))


class EntityConcept(Base):
    """A concept of a project: a feature, an external system, a decision or a term (see the module docstring)."""

    __tablename__ = "entity_concepts"
    __table_args__ = (
        CheckConstraint("kind IN ('feature', 'external_system', 'decision', 'term')", name="ck_entity_concepts_kind"),
        CheckConstraint(
            "curated_origin IS NULL OR curated_origin IN ('person', 'agent', 'unknown')",
            name="ck_entity_concepts_curated_origin",
        ),
        Index("uq_entity_concepts_project_normalized", "project_id", "normalized", unique=True),
        _partial("curated_by_id"),
        _partial("curated_on_behalf_of_id"),
        _partial("curated_via_api_key_id"),
        _partial("curated_agent_session_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    curated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    curated_origin: Mapped[str | None] = mapped_column(String(12), nullable=True)
    curated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    curated_via_api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    curated_agent_session_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    curated_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    curated_autonomous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    @property
    def curated(self) -> bool:
        return self.curated_at is not None

    def __repr__(self) -> str:
        return f"<EntityConcept {self.project_id}/{self.normalized!r} {self.kind}>"


class ConceptTerm(Base):
    """A name a concept is known by: its primary term (the name) or an alias such as "SSO"."""

    __tablename__ = "concept_terms"
    __table_args__ = (
        Index("uq_concept_terms_project_normalized", "project_id", "normalized", unique=True),
        Index("uq_concept_terms_primary", "concept_id", unique=True, postgresql_where=text("is_primary")),
        Index("ix_concept_terms_concept_id", "concept_id"),
        Index("ix_concept_terms_created_by_id", "created_by_id", postgresql_where=text("created_by_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    concept_id: Mapped[int] = mapped_column(ForeignKey("entity_concepts.id", ondelete="CASCADE"), nullable=False)
    # Denormalised from the concept, for the unique index.
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    term: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized: Mapped[str] = mapped_column(String(200), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # For short acronyms such as "CI": matched only as written (the matcher reads it).
    match_case: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"<ConceptTerm concept={self.concept_id} {self.normalized!r}{' primary' if self.is_primary else ''}>"


#: Who rejected a mention: foreign keys, each with a partial index (few rows are rejected).
REJECTED_FK_COLUMNS: tuple[str, ...] = ("rejected_by_id", "rejected_via_api_key_id", "rejected_on_behalf_of_id")


class ConceptMention(Base, ProvenanceMixin):
    """Where a concept is mentioned: the source, the passage, its span and the model's confidence.

    Provenance (``ProvenanceMixin``): extracted mentions have origin ``llm``
    (the model in ``origin_detail``) and stay unconfirmed until a person
    confirms them. ``rejected_at`` keeps a rejected mention, so the next run
    does not bring it back; ``rejected_by_id``, ``rejected_via_api_key_id``
    and ``rejected_on_behalf_of_id`` say who rejected it, as the
    ``confirmed_*`` columns say who confirmed it (cleared by a later confirm).
    """

    __tablename__ = "concept_mentions"
    __table_args__ = (
        CheckConstraint(MENTION_ONE_SOURCE_SQL, name="ck_concept_mentions_one_source"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_concept_mentions_confidence"),
        CheckConstraint("span_start >= 0 AND span_end >= span_start", name="ck_concept_mentions_span"),
        Index(
            "uq_concept_mentions_concept_source",
            "concept_id",
            "source_issue_id",
            "source_wiki_page_id",
            "source_passage_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_concept_mentions_source_issue_id", "source_issue_id"),
        Index("ix_concept_mentions_source_wiki_page_id", "source_wiki_page_id"),
        Index(
            "ix_concept_mentions_source_meeting_id",
            "source_meeting_id",
            postgresql_where=text("source_meeting_id IS NOT NULL"),
        ),
        Index(
            "ix_concept_mentions_source_passage_id",
            "source_passage_id",
            postgresql_where=text("source_passage_id IS NOT NULL"),
        ),
        *provenance_table_args("concept_mentions"),
        *(
            Index(f"ix_concept_mentions_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))
            for column in REJECTED_FK_COLUMNS
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    concept_id: Mapped[int] = mapped_column(ForeignKey("entity_concepts.id", ondelete="CASCADE"), nullable=False)
    source_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    source_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    # A transcript passage (schema ``conv``, no foreign key) and its meeting; both or neither.
    source_meeting_id: Mapped[int | None] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=True)
    source_passage_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    passage: Mapped[str] = mapped_column(Text, nullable=False)
    span_start: Mapped[int] = mapped_column(Integer, nullable=False)
    span_end: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    # How often the concept's terms occur in the source (a rule match counts them; a model's mention is 1).
    match_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    rejected_via_api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    rejected_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    @property
    def source(self) -> tuple[str, int]:
        """The item the mention is in: the issue, the page, or for a transcript passage its meeting."""
        if self.source_issue_id is not None:
            return ("issue", self.source_issue_id)
        if self.source_passage_id is not None:
            return ("meeting", int(self.source_meeting_id or 0))
        return ("wiki_page", int(self.source_wiki_page_id or 0))

    @property
    def source_key(self) -> tuple[str, int | uuid.UUID]:
        """What one row per concept is kept for: the issue, the page or the passage."""
        if self.source_passage_id is not None:
            return (SOURCE_PASSAGE, self.source_passage_id)
        return self.source

    def __repr__(self) -> str:
        return f"<ConceptMention concept={self.concept_id} {self.source} {self.confidence:.2f}>"


class ConceptExtractionSource(Base):
    """What was last sent to the model for one source: its hash, when, and what came of it."""

    __tablename__ = "concept_extraction_sources"
    __table_args__ = (
        CheckConstraint(_ONE_SOURCE, name="ck_concept_extraction_sources_one_source"),
        CheckConstraint("status IN ('done', 'rejected', 'failed')", name="ck_concept_extraction_sources_status"),
        CheckConstraint("failures >= 0", name="ck_concept_extraction_sources_failures"),
        Index(
            "uq_concept_extraction_sources_source",
            "source_issue_id",
            "source_wiki_page_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_concept_extraction_sources_project_id", "project_id"),
        Index("ix_concept_extraction_sources_source_wiki_page_id", "source_wiki_page_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    source_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    source_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    # Failed calls for this content (status ``failed``); reset by a usable or rejected answer.
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    extracted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"<ConceptExtractionSource project={self.project_id} {self.status}>"
