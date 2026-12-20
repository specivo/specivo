"""RecurrenceException model — per-occurrence skip / override for a recurring pattern.

This is the iCal EXDATE / RECURRENCE-ID analog. It is a separate table (rather than
columns on Issue) because exceptions must be able to exist *before* and *without* a
materialised issue:

- ``skip``     — EXDATE: the occurrence is never generated and never counts as a
  completion. The expansion engine drops it (without consuming a ``COUNT``).
- ``override`` — RECURRENCE-ID: a single occurrence whose field values (or datetime)
  differ from the template. ``override_payload`` carries the per-field changes applied
  on top of the template at generation time.

A skip the generator records itself carries why in ``reason``: the pattern's
author is not active (``author_inactive``), the project's issue tracking is off
(``issue_tracking_off``), or the author may no longer add issues in the
project (``author_not_permitted``), or the person an agent author works for
was refused (``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``), or
that agent now works for another person than when it saved the pattern
(``on_behalf_of_reassigned``). The same three for the agent that saved the
pattern last, when it is not the author, are ``last_writer_not_permitted``,
``last_writer_inactive`` and ``last_writer_reassigned``. With
a ``*_not_permitted`` reason, ``missing_permission`` names the permission that
was lacking (``add_issues`` or ``set_issues_private``); a skip or override a
person or agent saves has neither. A template status refused by the author's
workflow or their person's workflow records ``template_status_not_allowed``
without a missing permission.

Once an (overridden) instance is materialised, ``materialized_issue_id`` records it, so
the table doubles as the dedupe ledger for overrides.
"""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from specivo.models.base import Base, TimestampMixin

#: The generator's skip reason when the pattern's author is not active (deactivated, locked, a system account).
REASON_AUTHOR_INACTIVE = "author_inactive"
#: The generator's skip reason when the pattern's author may not add issues in the project.
REASON_AUTHOR_NOT_PERMITTED = "author_not_permitted"
#: The generator's skip reason when an agent (the author or the last writer) now works for another person
#: (or for nobody, or for somebody after working for nobody) than when it saved the pattern.
REASON_ON_BEHALF_OF_REASSIGNED = "on_behalf_of_reassigned"
#: The prefix of the generator's skip reasons for the agent that saved a pattern last (not its author):
#: ``last_writer_not_permitted``, ``last_writer_inactive``, ``last_writer_reassigned``, the ``on_behalf_of_*``
#: refusal of that agent with this prefix instead.
LAST_WRITER_PREFIX = "last_writer_"
REASON_LAST_WRITER_NOT_PERMITTED = "last_writer_not_permitted"
REASON_LAST_WRITER_INACTIVE = "last_writer_inactive"
REASON_LAST_WRITER_REASSIGNED = "last_writer_reassigned"
#: The generator's skip reason when the project's issue tracking module is off: nobody could see the issue.
REASON_ISSUE_TRACKING_OFF = "issue_tracking_off"

#: The generator's skip reason when the author or their person cannot create in the template status.
REASON_TEMPLATE_STATUS_NOT_ALLOWED = "template_status_not_allowed"

#: A reason is a refusal code, and only on a skip (migration 0164 holds a copy).
REASON_CHECK_SQL = (
    "reason IS NULL OR (kind = 'skip' AND reason IN ('on_behalf_of_not_permitted', 'on_behalf_of_inactive',"
    " 'on_behalf_of_reassigned', 'author_not_permitted', 'author_inactive', 'last_writer_not_permitted',"
    " 'last_writer_inactive', 'last_writer_reassigned', 'issue_tracking_off', 'template_status_not_allowed'))"
)


#: A missing permission goes only with a ``*_not_permitted`` reason: ``add_issues`` or
#: ``set_issues_private``, of a person or of the author (``IS NOT NULL``: a CHECK passes on NULL, so
#: ``reason = ...`` alone would let a permission through without a reason). Migration 0140 holds a copy.
MISSING_PERMISSION_CHECK_SQL = (
    "missing_permission IS NULL OR (reason IS NOT NULL AND"
    " reason IN ('on_behalf_of_not_permitted', 'author_not_permitted', 'last_writer_not_permitted')"
    " AND missing_permission IN ('add_issues', 'set_issues_private'))"
)


class RecurrenceException(Base, TimestampMixin):
    """A skip or override for one scheduled occurrence of a recurring pattern."""

    __tablename__ = "recurrence_exceptions"

    __table_args__ = (
        UniqueConstraint(
            "recurring_pattern_id",
            "occurrence_at",
            name="uq_recurrence_exception",
        ),
        # Deleting an issue clears the link; most exceptions have none.
        Index(
            "ix_recurrence_exceptions_materialized_issue_id",
            "materialized_issue_id",
            postgresql_where=text("materialized_issue_id IS NOT NULL"),
        ),
        CheckConstraint(
            "kind IN ('skip','override')",
            name="ck_recurrence_exceptions_kind",
        ),
        CheckConstraint(REASON_CHECK_SQL, name="ck_recurrence_exceptions_reason"),
        CheckConstraint(MISSING_PERMISSION_CHECK_SQL, name="ck_recurrence_exceptions_missing_permission"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    recurring_pattern_id: Mapped[int] = mapped_column(
        ForeignKey("recurring_patterns.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The *scheduled* occurrence this exception refers to (UTC).
    occurrence_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    kind: Mapped[str] = mapped_column(String(10), nullable=False)

    override_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Why the generator skipped the occurrence itself (a refusal code); None for a saved skip or override.
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # The permission lacking, with a ``*_not_permitted`` reason; None otherwise or when unknown.
    missing_permission: Mapped[str | None] = mapped_column(String(40), nullable=True)

    materialized_issue_id: Mapped[int | None] = mapped_column(
        ForeignKey("issues.id", ondelete="SET NULL"),
        nullable=True,
    )

    pattern = relationship("RecurringPattern", back_populates="exceptions", lazy="raise")

    def __repr__(self) -> str:
        return (
            f"<RecurrenceException id={self.id} pattern_id={self.recurring_pattern_id} "
            f"kind={self.kind!r} occurrence_at={self.occurrence_at!r}>"
        )
