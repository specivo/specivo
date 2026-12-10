"""Dismissed findings of the knowledge health report.

Findings themselves are computed on request (``specivo.services.knowledge_health``)
and never stored; only a dismissal is. A dismissal names the rule and the
finding's **subject** in exactly one typed column (an issue, a wiki page, a
decision or a meeting action item), and keeps the fingerprint of the facts the finding had when it was
dismissed: the report hides the finding while its fingerprint is the same and
shows it again once the facts change.

Adding a subject kind
---------------------
Add its column to :class:`KnowledgeFindingDismissal` (nullable, ``ON DELETE
CASCADE`` where the subject has a table in this schema; a plain integer for a
soft reference), add the column's name to :data:`SUBJECT_COLUMNS`, which feeds
the one-subject check and the per-column unique index, and write a migration
that adds the column and its index and replaces ``ck_knowledge_finding_dismissals_one_subject``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base

RULE_MAX = 40
FINGERPRINT_LENGTH = 64
REASON_MAX = 255

#: The subject columns of a dismissal; exactly one is set.
SUBJECT_COLUMNS: tuple[str, ...] = (
    "subject_issue_id",
    "subject_wiki_page_id",
    "subject_decision_id",
    "subject_action_item_id",
)

ONE_SUBJECT_CHECK_SQL = f"num_nonnulls({', '.join(SUBJECT_COLUMNS)}) = 1"


def subject_index_name(column: str) -> str:
    """The unique index of one subject column: one dismissal per subject and rule."""
    return f"uq_knowledge_finding_dismissals_{column}_rule"


class KnowledgeFindingDismissal(Base):
    """A finding someone dismissed: the rule, its subject and the fingerprint of its facts then."""

    __tablename__ = "knowledge_finding_dismissals"

    __table_args__ = (
        CheckConstraint(ONE_SUBJECT_CHECK_SQL, name="ck_knowledge_finding_dismissals_one_subject"),
        # One per subject and rule; led by the subject, so it also serves the subject's foreign key.
        *(
            Index(
                subject_index_name(column), column, "rule", unique=True, postgresql_where=text(f"{column} IS NOT NULL")
            )
            for column in SUBJECT_COLUMNS
        ),
        Index("ix_knowledge_finding_dismissals_project_id_rule", "project_id", "rule"),
        Index("ix_knowledge_finding_dismissals_dismissed_by_id", "dismissed_by_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    rule: Mapped[str] = mapped_column(String(RULE_MAX), nullable=False)
    subject_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    subject_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    subject_decision_id: Mapped[int | None] = mapped_column(
        ForeignKey("decisions.id", ondelete="CASCADE"), nullable=True
    )
    subject_action_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("meeting_action_items.id", ondelete="CASCADE"), nullable=True
    )
    fingerprint: Mapped[str] = mapped_column(String(FINGERPRINT_LENGTH), nullable=False)
    # Deleting the user keeps the dismissal (the finding stays dismissed); who did it is then unknown.
    dismissed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(REASON_MAX), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"<KnowledgeFindingDismissal id={self.id} rule={self.rule!r} project_id={self.project_id}>"
