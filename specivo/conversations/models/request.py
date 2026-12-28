"""Requests: bursts of client messages of a chat that wait for staff (``services/requests.py``).

A row covers the client messages of one thread (``thread_id`` NULL: outside
every thread) from ``first_number``, sent at ``opened_at``, to
``last_number``, sent at ``last_at``. Messages arrive in any order, so it is
their times that say what lies between; the numbers name the two ends.

- ``status``: ``open`` waits; ``answered`` has an answer (``answered_at``, and
  ``answered_number`` when it was a message, not a reaction); ``linked`` has
  the issue ``issue_id``; ``dismissed`` needs none.
- ``waiting_since``: from when the gap counts: ``opened_at``, or when a person
  marked or reopened it. ``due_at`` is that plus the project's gap, and once
  answered plus the longer gap until it needs an issue, which counts only in
  a project that asks for one. Gaps are working hours of the project.
- ``dismiss_reason``: what the person wrote, or ``message_removed`` when the
  messages were deleted; never in an audit row.
- ``remind_at``: when somebody is told next; NULL when nobody is. Usually
  ``due_at``, then twice the gap.
- ``reminder_level``: 0, 1 when the people responsible were told, 2 when the
  managers were too; back to 0 when the wait ends or begins again.
  ``reminded_at``: when last. At level 0 it says that people still have
  notifications of a wait that is over; the same transaction closes them
  (``request_reminders.settle``).

``project_id`` repeats the conversation's, for the indexes of the lists.
"""

from __future__ import annotations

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
    SmallInteger,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
from specivo.models.base import Base, LockVersionMixin, TimestampMixin

OPEN = "open"
ANSWERED = "answered"
LINKED = "linked"
DISMISSED = "dismissed"
REQUEST_STATUSES: tuple[str, ...] = (OPEN, ANSWERED, LINKED, DISMISSED)

#: Origins as core's provenance names them: the rule on client messages, somebody who marked one, a suggestion.
ORIGIN_RULE = "rule"
REQUEST_ORIGINS: tuple[str, ...] = (ORIGIN_RULE, "person", "agent", "llm", "unknown")
#: ``dismiss_reason`` when the messages were deleted.
MESSAGE_REMOVED = "message_removed"
REASON_MAX = 500

#: ``reminder_level``.
NOT_REMINDED, REMINDED, ESCALATED = 0, 1, 2

#: Check constraint SQL, shared by the model and the migration.
SPAN_CHECK_SQL = "opened_at <= last_at"
ANSWERED_CHECK_SQL = "status <> 'answered' OR answered_at IS NOT NULL"

_SOFT_REFERENCES = (
    "issue_id",
    "assignee_id",
    "dismissed_by_id",
    "created_by_id",
    "created_via_api_key_id",
    "created_agent_session_id",
    "created_on_behalf_of_id",
)


class Request(Base, TimestampMixin, LockVersionMixin):
    """One request; see the module docstring."""

    __tablename__ = "requests"
    __table_args__ = (
        CheckConstraint(in_list("status", REQUEST_STATUSES), name="ck_requests_status"),
        CheckConstraint(in_list("origin", REQUEST_ORIGINS), name="ck_requests_origin"),
        CheckConstraint(SPAN_CHECK_SQL, name="ck_requests_span"),
        CheckConstraint(ANSWERED_CHECK_SQL, name="ck_requests_answered"),
        Index("ix_requests_conversation_thread_status", "conversation_id", "thread_id", "status"),
        Index("ix_requests_status_due_at", "status", "due_at"),
        Index("ix_requests_project_status", "project_id", "status"),
        # The sweep's only question.
        Index("ix_requests_remind_at", "remind_at", postgresql_where=text("remind_at IS NOT NULL")),
        # Foreign keys: deleting a thread or a speaker clears them by these.
        Index("ix_requests_thread_id", "thread_id", postgresql_where=text("thread_id IS NOT NULL")),
        Index(
            "ix_requests_requester_speaker_id",
            "requester_speaker_id",
            postgresql_where=text("requester_speaker_id IS NOT NULL"),
        ),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        *(
            Index(f"ix_requests_{name}", name, postgresql_where=text(f"{name} IS NOT NULL"))
            for name in _SOFT_REFERENCES
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    thread_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.threads.id", ondelete="SET NULL"), nullable=True
    )
    first_number: Mapped[int] = mapped_column(Integer, nullable=False)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False)
    requester_speaker_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.speakers.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=OPEN, server_default=text(f"'{OPEN}'"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    waiting_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    answered_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    issue_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assignee_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dismissed_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dismiss_reason: Mapped[str | None] = mapped_column(String(REASON_MAX), nullable=True)
    reminder_level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    origin: Mapped[str] = mapped_column(String(12), nullable=False, default="unknown", server_default=text("'unknown'"))
    origin_detail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_via_api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_autonomous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
