"""Passage links: a passage, a range of passages or a span inside one, linked to an issue or a wiki page.

``passage_links``
    ``passage_id`` is the passage (the first of a range) and
    ``passage_number`` its number; ``end_passage_id`` / ``end_passage_number``
    the last passage of a range in the same conversation (NULL for one
    passage). ``span_start`` / ``span_end`` are code points: for one passage
    a span of it (both set) or the whole passage (both NULL); for a range,
    each on its own, where the words begin in the first passage (NULL: at its
    start, never 0) and where they stop in the last (NULL: at its end), so a
    range without offsets is whole passages
    (``specivo.services.passage_link_extents``). ``span_dropped_at`` is when
    a transcript edit, split or merge gave up an offset because its words
    changed or were cut away (the link then covers the whole passage at that
    end, or after a merge that passage's words in the merged one).
    ``conversation_id`` is the passage's conversation, so the readers of a
    meeting and of a quote filter by it in one statement. The passages live
    in schema ``conv``: there is **no foreign key** to them, so the link hooks
    move or delete links whenever passages are split, merged, deleted or
    replaced, and a meeting's or project's delete removes its links
    explicitly (``specivo.services.passage_link_hooks``). ``link_type`` is
    ``discussed``, ``created_from`` (the issue was created from the passage)
    or ``action_for``. The target is exactly one issue or one wiki page.
    One link per passage, type and target.

    The provenance columns (:class:`ProvenanceMixin`) say who or what made
    the link and for whom; ``rejected_at`` keeps a rejected rule link, so the
    rule does not make it again.

A link stores no copy of the quoted words: a quote is read from
``passages.text``, which holds the placeholder where text was redacted.
Who may read a link is the meeting's rule
(``specivo.services.meeting_visibility``) and the target's.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

LINK_DISCUSSED = "discussed"
LINK_CREATED_FROM = "created_from"
LINK_ACTION_FOR = "action_for"
LINK_TYPES: tuple[str, ...] = (LINK_DISCUSSED, LINK_CREATED_FROM, LINK_ACTION_FOR)

#: ``origin_detail`` of a link the issue-key rule made.
RULE_ISSUE_KEY = "issue_key"

#: Check constraint SQL, shared by the model and the migration.
LINK_TYPE_CHECK_SQL = "link_type IN (" + ", ".join(f"'{t}'" for t in LINK_TYPES) + ")"
ONE_TARGET_CHECK_SQL = "num_nonnulls(target_issue_id, target_wiki_page_id) = 1"
SPAN_CHECK_SQL = (
    "(end_passage_id IS NULL AND ((span_start IS NULL AND span_end IS NULL) OR "
    "(span_start IS NOT NULL AND span_end IS NOT NULL AND span_start >= 0 AND span_end > span_start))) OR "
    "(end_passage_id IS NOT NULL AND (span_start IS NULL OR span_start > 0) AND (span_end IS NULL OR span_end > 0))"
)
RANGE_CHECK_SQL = (
    "(end_passage_id IS NULL AND end_passage_number IS NULL) OR "
    "(end_passage_id IS NOT NULL AND end_passage_number IS NOT NULL AND end_passage_id <> passage_id)"
)


class PassageLink(Base, ProvenanceMixin):
    """One passage link; see the module docstring."""

    __tablename__ = "passage_links"

    __table_args__ = (
        CheckConstraint(LINK_TYPE_CHECK_SQL, name="ck_passage_links_link_type"),
        CheckConstraint(ONE_TARGET_CHECK_SQL, name="ck_passage_links_one_target"),
        CheckConstraint(SPAN_CHECK_SQL, name="ck_passage_links_span"),
        CheckConstraint(RANGE_CHECK_SQL, name="ck_passage_links_range"),
        Index("ix_passage_links_conversation_id", "conversation_id"),
        # For the passage's own lookups and the removal with a passage (the unique indexes are partial).
        Index("ix_passage_links_passage_id", "passage_id"),
        Index("ix_passage_links_end_passage_id", "end_passage_id", postgresql_where=text("end_passage_id IS NOT NULL")),
        Index(
            "uq_passage_links_issue",
            "passage_id",
            "link_type",
            "target_issue_id",
            unique=True,
            postgresql_where=text("target_issue_id IS NOT NULL"),
        ),
        Index(
            "uq_passage_links_wiki_page",
            "passage_id",
            "link_type",
            "target_wiki_page_id",
            unique=True,
            postgresql_where=text("target_wiki_page_id IS NOT NULL"),
        ),
        Index(
            "ix_passage_links_target_issue_id", "target_issue_id", postgresql_where=text("target_issue_id IS NOT NULL")
        ),
        Index(
            "ix_passage_links_target_wiki_page_id",
            "target_wiki_page_id",
            postgresql_where=text("target_wiki_page_id IS NOT NULL"),
        ),
        Index("ix_passage_links_rejected_by_id", "rejected_by_id", postgresql_where=text("rejected_by_id IS NOT NULL")),
        *provenance_table_args("passage_links"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    passage_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    passage_number: Mapped[int] = mapped_column(Integer, nullable=False)
    end_passage_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    end_passage_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    link_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    target_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    span_dropped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
