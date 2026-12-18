"""Excerpts: a citable selection inside one conversation, made of one or more parts, in schema ``conv``.

Tables
------
``excerpts``
    One selection of a conversation (``conversation_id``, ``ON DELETE
    CASCADE``), with an optional ``title`` and who made it: the provenance
    columns of core's links (``origin``, ``origin_detail``, ``created_by_id``,
    ``created_via_api_key_id``, ``created_agent_session_id``,
    ``created_on_behalf_of_id``, ``created_autonomous``) as plain ids, since
    no foreign key leaves schema ``conv``. Core names an excerpt by id only
    (passage links, decision sources, action items): when an excerpt goes,
    the conversations package tells core through the removal hook
    (``passage_hooks.register_excerpts_removed``), and core drops or clears
    what pointed at it.
``excerpt_parts``
    The parts of an excerpt, ``position`` 1..n in time order. A part runs
    from ``passage_id`` (number ``passage_number``) to ``end_passage_id``
    (``end_passage_number``; NULL for one passage), with the offsets of
    passage links before excerpts: for one passage, ``span_start`` and
    ``span_end`` both set (a span of it) or both NULL (all of it); for a
    range, each on its own, where the words begin in the first passage (NULL:
    at its start, never 0) and where they stop in the last (NULL: at its
    end). ``span_dropped_at`` is when a transcript edit, split or merge gave
    up an offset of the part. Parts are kept sorted and without overlaps:
    parts that overlap or touch are merged into one on every write
    (``excerpts.normalize``).

The passages have no foreign key from the parts (they are partitioned, and a
part names passages by id and number like the links did): the excerpt hooks
(``excerpt_hooks``) move, shrink or remove parts whenever passages are
split, merged, edited, redacted, deleted or replaced, inside the edit's
transaction. Who may read an excerpt is its conversation's owner's rule (for
a meeting ``specivo.services.meeting_visibility``).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
from specivo.models.base import Base, TimestampMixin

#: The longest title of an excerpt.
TITLE_MAX = 200
#: The most parts one excerpt holds.
MAX_PARTS = 50

#: Origins as core's provenance names them (a string here: this package imports no core model).
EXCERPT_ORIGINS: tuple[str, ...] = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
#: An excerpt of the issue-key rule follows the text: a split or merge keeps it on one whole passage.
ORIGIN_RULE = "rule"
DETAIL_ISSUE_KEY = "issue_key"

#: The columns a core provenance stamp fills (``provenance.stamp(...).columns()``).
STAMP_COLUMNS: tuple[str, ...] = (
    "origin",
    "origin_detail",
    "created_by_id",
    "created_via_api_key_id",
    "created_agent_session_id",
    "created_on_behalf_of_id",
    "created_autonomous",
)

#: Check constraint SQL, shared by the model and the migration (the rules of passage links before excerpts).
PART_SPAN_CHECK_SQL = (
    "(end_passage_id IS NULL AND ((span_start IS NULL AND span_end IS NULL) OR "
    "(span_start IS NOT NULL AND span_end IS NOT NULL AND span_start >= 0 AND span_end > span_start))) OR "
    "(end_passage_id IS NOT NULL AND (span_start IS NULL OR span_start > 0) AND (span_end IS NULL OR span_end > 0))"
)
PART_RANGE_CHECK_SQL = (
    "(end_passage_id IS NULL AND end_passage_number IS NULL) OR "
    "(end_passage_id IS NOT NULL AND end_passage_number IS NOT NULL AND end_passage_id <> passage_id)"
)
TITLE_CHECK_SQL = "title IS NULL OR length(btrim(title)) > 0"


class Excerpt(Base, TimestampMixin):
    """One excerpt; see the module docstring."""

    __tablename__ = "excerpts"
    __table_args__ = (
        Index("ix_excerpts_conversation_id", "conversation_id", "id"),
        CheckConstraint(in_list("origin", EXCERPT_ORIGINS), name="ck_excerpts_origin"),
        CheckConstraint(TITLE_CHECK_SQL, name="ck_excerpts_title"),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index("ix_excerpts_created_by_id", "created_by_id", postgresql_where=text("created_by_id IS NOT NULL")),
        Index(
            "ix_excerpts_created_on_behalf_of_id",
            "created_on_behalf_of_id",
            postgresql_where=text("created_on_behalf_of_id IS NOT NULL"),
        ),
        Index(
            "ix_excerpts_created_via_api_key_id",
            "created_via_api_key_id",
            postgresql_where=text("created_via_api_key_id IS NOT NULL"),
        ),
        Index(
            "ix_excerpts_created_agent_session_id",
            "created_agent_session_id",
            postgresql_where=text("created_agent_session_id IS NOT NULL"),
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str | None] = mapped_column(String(TITLE_MAX), nullable=True)
    origin: Mapped[str] = mapped_column(String(12), nullable=False, default="unknown", server_default=text("'unknown'"))
    origin_detail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_via_api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_autonomous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    @property
    def follows_text(self) -> bool:
        """Whether the issue-key rule made it: a split or a merge keeps it on one whole passage."""
        return self.origin == ORIGIN_RULE and self.origin_detail == DETAIL_ISSUE_KEY


class ExcerptPart(Base):
    """One part of an excerpt; see the module docstring."""

    __tablename__ = "excerpt_parts"
    __table_args__ = (
        UniqueConstraint("excerpt_id", "position", name="uq_excerpt_parts_excerpt_position"),
        CheckConstraint("position > 0", name="ck_excerpt_parts_position"),
        CheckConstraint(PART_SPAN_CHECK_SQL, name="ck_excerpt_parts_span"),
        CheckConstraint(PART_RANGE_CHECK_SQL, name="ck_excerpt_parts_range"),
        # The hooks find the parts of a passage by either end.
        Index("ix_excerpt_parts_passage_id", "passage_id"),
        Index("ix_excerpt_parts_end_passage_id", "end_passage_id", postgresql_where=text("end_passage_id IS NOT NULL")),
        Index("ix_excerpt_parts_conversation_id", "conversation_id"),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    excerpt_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.excerpts.id", ondelete="CASCADE"), nullable=False
    )
    # The excerpt's conversation, so the hooks of a replace find the parts in one statement.
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    passage_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    passage_number: Mapped[int] = mapped_column(Integer, nullable=False)
    end_passage_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    end_passage_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_dropped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
