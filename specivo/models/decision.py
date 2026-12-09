"""The decision log: what a project decided, when, by whom, where, and what implements it.

A decision has a number within its project (``decision:ACME/12``), handed
out from ``projects.decision_sequence`` and never reused, also after a
delete. Who may read and write decisions is decided in
``specivo.services.decision_access``; what a reader is shown of a decision's
source and links in ``specivo.services.decision_items``.

Tables
------
``decisions``
    The decision: title, statement (Markdown), rationale, ``status``
    (``proposed``, ``accepted``, ``superseded``, ``rejected``), the day it
    was decided, whether it still needs an implementing issue, the decision
    that superseded it, and **where** it was decided: at most one source of
    an issue, a comment (a journal entry of an issue or a wiki page) or a
    wiki page (``ck_decisions_one_source``; the meetings add their own
    source columns to the same check). A deleted source leaves the decision
    without one. A meeting is a source too: the meeting alone
    (``source_meeting_id``), or one passage of it (``source_passage_id``
    with ``source_meeting_id``; the passage lives in schema ``conv``, so it
    has no foreign key and the passage hooks clear it when the passage goes,
    ``meeting_outcome_hooks``). A deleted meeting leaves the decision
    without a source. ``ProvenanceMixin`` records who recorded it, through
    which key, and for whom.
``decision_deciders``
    Who decided: a user, or a free-text name for someone without an
    account (exactly one per row). A user who is deleted drops out of the
    list (``ON DELETE CASCADE``: a ``SET NULL`` would break the
    exactly-one check); the audit log keeps who recorded it.
``decision_links``
    The issues that implement a decision (``implemented_by``), the wiki
    pages that document it (``documented_in``) and items related to it
    (``relates``): exactly one target, once per decision, type and target,
    with the provenance of whoever added it. A deleted target deletes the link.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, LockVersionMixin, TimestampMixin
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

STATUS_PROPOSED = "proposed"
STATUS_ACCEPTED = "accepted"
STATUS_SUPERSEDED = "superseded"
STATUS_REJECTED = "rejected"
STATUSES: tuple[str, ...] = (STATUS_PROPOSED, STATUS_ACCEPTED, STATUS_SUPERSEDED, STATUS_REJECTED)

LINK_IMPLEMENTED_BY = "implemented_by"
LINK_DOCUMENTED_IN = "documented_in"
LINK_RELATES = "relates"
LINK_TYPES: tuple[str, ...] = (LINK_IMPLEMENTED_BY, LINK_DOCUMENTED_IN, LINK_RELATES)

TITLE_MAX = 255
DECIDER_NAME_MAX = 200

#: The source columns of a decision with a foreign key; at most one is set.
SOURCE_COLUMNS: tuple[str, ...] = ("source_issue_id", "source_journal_id", "source_wiki_page_id", "source_meeting_id")
#: The sources that are not a meeting: a passage source goes with none of them (its meeting is its home).
_ITEM_SOURCES = "source_issue_id, source_journal_id, source_wiki_page_id"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


STATUS_CHECK_SQL = _in("status", STATUSES)
LINK_TYPE_CHECK_SQL = _in("link_type", LINK_TYPES)
# A passage needs no meeting in the check: deleting the meeting sets only ``source_meeting_id`` to NULL
# (the meeting delete clears the passage too, ``meeting_outcome_hooks``), and a passage without its meeting
# is never shown.
ONE_SOURCE_CHECK_SQL = (
    f"num_nonnulls({', '.join(SOURCE_COLUMNS)}) <= 1 AND "
    f"(source_passage_id IS NULL OR num_nonnulls({_ITEM_SOURCES}) = 0)"
)
ONE_DECIDER_CHECK_SQL = "num_nonnulls(user_id, name) = 1"
ONE_TARGET_CHECK_SQL = "num_nonnulls(target_issue_id, target_wiki_page_id) = 1"


class Decision(Base, TimestampMixin, LockVersionMixin, ProvenanceMixin):
    """One decision of a project; see the module docstring."""

    __tablename__ = "decisions"

    __table_args__ = (
        UniqueConstraint("project_id", "number", name="uq_decisions_project_number"),
        CheckConstraint("number > 0", name="ck_decisions_number"),
        CheckConstraint(STATUS_CHECK_SQL, name="ck_decisions_status"),
        CheckConstraint(ONE_SOURCE_CHECK_SQL, name="ck_decisions_one_source"),
        CheckConstraint("superseded_by_id IS NULL OR superseded_by_id <> id", name="ck_decisions_not_self"),
        Index("ix_decisions_author_id", "author_id"),
        *(
            Index(f"ix_decisions_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))
            for column in ("superseded_by_id", *SOURCE_COLUMNS, "source_passage_id")
        ),
        *provenance_table_args("decisions"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(TITLE_MAX), nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=STATUS_ACCEPTED, server_default=text(f"'{STATUS_ACCEPTED}'")
    )
    decided_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    # False silences the "decision without an implementing issue" rule of the knowledge health report.
    needs_implementation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    superseded_by_id: Mapped[int | None] = mapped_column(ForeignKey("decisions.id", ondelete="SET NULL"), nullable=True)
    source_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    source_journal_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("journals.id", ondelete="SET NULL"), nullable=True
    )
    source_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="SET NULL"), nullable=True
    )
    source_meeting_id: Mapped[int | None] = mapped_column(ForeignKey("meetings.id", ondelete="SET NULL"), nullable=True)
    # A passage of the source meeting (schema ``conv``, no foreign key).
    source_passage_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)

    def __repr__(self) -> str:
        return f"<Decision id={self.id} project_id={self.project_id} number={self.number}>"


class DecisionDecider(Base):
    """A person who took a decision: a user, or a free-text name (exactly one)."""

    __tablename__ = "decision_deciders"

    __table_args__ = (
        CheckConstraint(ONE_DECIDER_CHECK_SQL, name="ck_decision_deciders_one_person"),
        Index(
            "uq_decision_deciders_decision_user",
            "decision_id",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
        Index(
            "uq_decision_deciders_decision_name",
            "decision_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("name IS NOT NULL"),
        ),
        # Reads a decision's deciders in order; also the index its decision_id foreign key needs.
        Index("ix_decision_deciders_decision_id_position", "decision_id", "position"),
        Index("ix_decision_deciders_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    decision_id: Mapped[int] = mapped_column(ForeignKey("decisions.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    name: Mapped[str | None] = mapped_column(String(DECIDER_NAME_MAX), nullable=True)
    # The order the deciders were given in.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))


class DecisionLink(Base, TimestampMixin, ProvenanceMixin):
    """A decision tied to one issue or one wiki page, as ``implemented_by``, ``documented_in`` or ``relates``."""

    __tablename__ = "decision_links"

    __table_args__ = (
        CheckConstraint(LINK_TYPE_CHECK_SQL, name="ck_decision_links_link_type"),
        CheckConstraint(ONE_TARGET_CHECK_SQL, name="ck_decision_links_one_target"),
        Index(
            "uq_decision_links_decision_type_target",
            "decision_id",
            "link_type",
            "target_issue_id",
            "target_wiki_page_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index(
            "ix_decision_links_target_issue_id", "target_issue_id", postgresql_where=text("target_issue_id IS NOT NULL")
        ),
        Index(
            "ix_decision_links_target_wiki_page_id",
            "target_wiki_page_id",
            postgresql_where=text("target_wiki_page_id IS NOT NULL"),
        ),
        *provenance_table_args("decision_links"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    decision_id: Mapped[int] = mapped_column(ForeignKey("decisions.id", ondelete="CASCADE"), nullable=False)
    link_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    target_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
