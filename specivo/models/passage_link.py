"""Passage links: an excerpt of a meeting (one or more runs of passages) linked to an issue or a wiki page.

``passage_links``
    ``excerpt_id`` is the excerpt quoted (schema ``conv``, ``conv.excerpts``:
    its parts, passages and offsets live there,
    ``specivo.conversations.services.excerpts``). There is **no foreign key**
    to it: the boundary allows none. When an excerpt goes with its passages
    (a delete, a replace import), the conversations package tells core first
    and the links go with it (``specivo.services.passage_link_hooks``); a
    meeting's or project's delete removes its links explicitly.
    ``conversation_id`` is the excerpt's conversation, so the readers of a
    meeting and of a quote filter by it in one statement. ``link_type`` is
    ``discussed``, ``created_from`` (the issue was created from the excerpt)
    or ``action_for``. The target is exactly one issue or one wiki page. One
    link per excerpt, type and target.

    The provenance columns (:class:`ProvenanceMixin`) say who or what made
    the link and for whom; ``rejected_at`` keeps a rejected rule link, so the
    rule does not make it again.

A link stores no copy of the quoted words (an issue that holds a copy is
recorded in ``passage_quote_copies``, which outlives the link): a quote is read from
``passages.text`` through the excerpt, which holds the placeholder where
text was redacted. Who may read a link is the meeting's rule
(``specivo.services.meeting_visibility``) and the target's.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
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


class PassageLink(Base, ProvenanceMixin):
    """One passage link; see the module docstring."""

    __tablename__ = "passage_links"

    __table_args__ = (
        CheckConstraint(LINK_TYPE_CHECK_SQL, name="ck_passage_links_link_type"),
        CheckConstraint(ONE_TARGET_CHECK_SQL, name="ck_passage_links_one_target"),
        Index("ix_passage_links_conversation_id", "conversation_id"),
        # For the excerpt's own lookups and the removal with an excerpt (the unique indexes are partial).
        Index("ix_passage_links_excerpt_id", "excerpt_id"),
        Index(
            "uq_passage_links_issue",
            "excerpt_id",
            "link_type",
            "target_issue_id",
            unique=True,
            postgresql_where=text("target_issue_id IS NOT NULL"),
        ),
        Index(
            "uq_passage_links_wiki_page",
            "excerpt_id",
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
    excerpt_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    link_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    target_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
