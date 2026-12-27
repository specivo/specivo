"""Journal and JournalDetail models for issue/wiki change tracking and comments."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from specivo.models.base import Base, TimestampMixin

JOURNAL_SOURCE_WEB = "web"
JOURNAL_SOURCE_EMAIL = "email"
#: Written by the issue mirror: an outsider's comment, or what happened to the issue on its forge.
JOURNAL_SOURCE_FORGE = "forge"


class Journal(Base, TimestampMixin):
    """A single entry in the activity stream for an issue or wiki page.

    A journal may contain:
    - Only field changes (pure audit entry, notes=None)
    - Only a comment (notes set, no details)
    - Both field changes and a comment (e.g. status change + explanation)

    Typed FKs (C3 fix)
    -------------------
    Polymorphic ``journalized_type`` + ``journalized_id`` are replaced with
    separate ``issue_id`` / ``wiki_page_id`` FK columns plus a CHECK constraint
    that enforces exactly one is non-null.  This provides real referential
    integrity (CASCADE delete) without orphan cleanup jobs.

    Sequence numbering (N6 fix)
    ---------------------------
    ``sequence`` is a per-entity counter (1, 2, 3 ...) used in EntityRef keys
    like ``ACME-15#3``.  Assigned atomically by JournalService using a MAX+1
    query inside the same transaction.

    Project denormalization (I10 fix)
    ----------------------------------
    ``project_id`` is denormalized from the parent entity to enable efficient
    project-scoped activity feed queries without a JOIN.  Set once at creation
    and never updated (exception: if an issue moves projects, a background task
    updates the denormalized value).
    """

    __tablename__ = "journals"

    __table_args__ = (
        CheckConstraint("source IN ('web', 'api', 'mcp', 'import', 'email', 'forge')", name="ck_journals_source"),
        # C3 fix: exactly one parent entity must be set
        CheckConstraint(
            "(issue_id IS NOT NULL)::int + (wiki_page_id IS NOT NULL)::int = 1",
            name="ck_journals_one_parent",
        ),
        # Per-entity sequence uniqueness
        UniqueConstraint("issue_id", "sequence", name="uq_journals_issue_sequence"),
        # Composite index for project activity feed (I10 fix)
        Index("idx_journals_project_created", "project_id", "created_at"),
        # The dashboard activity feed: the newest entries of the whole instance in
        # order, so a feed read stops after its page instead of sorting every
        # journal the reader can reach (migration 0145).
        Index("ix_journals_created_at_id", text("created_at DESC"), text("id DESC")),
        # Deleting an API key clears it (SET NULL). Partial: most entries are not written through a key.
        Index("ix_journals_api_key_id", "api_key_id", postgresql_where=text("api_key_id IS NOT NULL")),
        # Deleting a comment (or its issue) clears the replies' link (SET NULL). Partial: most are no reply.
        Index("ix_journals_reply_to_id", "reply_to_id", postgresql_where=text("reply_to_id IS NOT NULL")),
        # No index on edited_by_id, resolved_by_id or on_behalf_of_id (migration 0154): users
        # are never deleted and no read starts from them (schema guard allow-list).
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default=JOURNAL_SOURCE_WEB, server_default=JOURNAL_SOURCE_WEB
    )

    # ------------------------------------------------------------------
    # Parent entity (typed FKs — exactly one must be set)
    # ------------------------------------------------------------------

    # Led by uq_journals_issue_sequence (issue_id, sequence).
    issue_id: Mapped[int | None] = mapped_column(
        ForeignKey("issues.id", ondelete="CASCADE"),
        nullable=True,
    )
    wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE", name="fk_journals_wiki_page_id"),
        nullable=True,
        index=True,
    )

    # Denormalized project_id — set by JournalService, never updated after creation.
    # Led by idx_journals_project_created (project_id, created_at).
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    # ------------------------------------------------------------------
    # Authorship
    # ------------------------------------------------------------------

    # Indexed for the dashboard's activity of one person (``dashboard_activity``).
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    # Agent attribution — FK added once api_keys table exists (already present)
    api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The person an agent acted for, copied from the acting principal when the
    # entry is written (``specivo.services.acting_principal``; set by
    # ``JournalService``): "by build-bot on behalf of Alex".
    on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The agent session (connection window, ``agent_sessions.id``) the row was written in, stamped on
    # insert from the acting principal (``acted_for_stamps``); the evidence trail starts here. A plain
    # integer like ``security_audit_logs.agent_session_id``: the audit rows outlive the session row.
    agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # ------------------------------------------------------------------
    # Content
    # ------------------------------------------------------------------

    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    is_private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Version zero belongs to description history, outside the activity stream.
    is_description_baseline: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # Per-entity sequence number (1, 2, 3 ...) for EntityRef keys
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)

    # ------------------------------------------------------------------
    # Threading (1-level reply support)
    # ------------------------------------------------------------------

    reply_to_id: Mapped[int | None] = mapped_column(
        ForeignKey("journals.id", ondelete="SET NULL"),
        nullable=True,
    )

    # ------------------------------------------------------------------
    # Thread resolution (Linear-style)
    # ------------------------------------------------------------------

    is_resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    resolved_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------

    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    edited_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # ------------------------------------------------------------------
    # Relationships (lazy="raise" — use selectinload explicitly)
    # ------------------------------------------------------------------

    user = relationship("User", foreign_keys=[user_id], lazy="raise")
    resolved_by = relationship("User", foreign_keys=[resolved_by_id], lazy="raise")
    details = relationship(
        "JournalDetail",
        back_populates="journal",
        lazy="raise",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Journal id={self.id} issue_id={self.issue_id} sequence={self.sequence} user_id={self.user_id}>"


# ``JournalDetail.property`` of a custom field change whose values are the ids
# of people / of versions, so history can name them.
CF_USER = "cf_user"
CF_VERSION = "cf_version"
# ``JournalDetail.property`` of a file attached to or removed from the issue.
# ``prop_key`` is the attachment's id (empty when it is not known, as for a
# file an import names but did not bring over); the file name is the new
# value when the file was added, the old value when it was removed, kept so
# history can name a file that is gone.
ATTACHMENT_DETAIL = "attachment"
# ``JournalDetail.property`` of a sprint the issue is in being started or
# completed. ``prop_key`` is the event (one of :data:`SPRINT_EVENTS`), the old
# value the sprint's id and the new value its name at the time.
SPRINT_DETAIL = "sprint"
# ``JournalDetail.property`` of an issue generated from a recurring pattern.
# ``prop_key`` is ``pattern``, the old value the pattern's id and the new value
# its name at the time (never shown: readers get the current name, and only
# when they may see the pattern, ``activity_lookups``).
RECURRING_DETAIL = "recurring"
SPRINT_EVENTS = ("started", "completed")
# ``JournalDetail.property`` of a move a scheduling cascade made. ``prop_key`` is
# why (one of :data:`SCHEDULE_REASONS`), the new value the display key of the
# predecessor or parent it moved with, the old value the relation's delay in
# days (None for no delay). Readers are shown that key only when they may see
# the issue (``ActivityLookups.schedule_ref``); others read a generic line.
SCHEDULE_DETAIL = "schedule"
SCHEDULE_REASONS = ("follows", "parent")
# ``JournalDetail.property`` of a change to the delay of a ``precedes`` relation.
# ``prop_key`` is the display key of the issue at the other end (readers who may
# not see it are not shown the change, as for a relation change), the values
# are the old and new delay in days (None for no delay).
RELATION_DELAY_DETAIL = "relation_delay"
# ``JournalDetail.property`` values of a change to a field the issue page shows
# (a standard field, the description, or a custom field). Files, relations,
# sprint events and the recurring source are history only.
FIELD_DETAILS = ("attr", "cf", CF_USER, CF_VERSION)


class JournalDetail(Base):
    """One field change within a journal entry.

    For description changes: ``property="attr"``, ``prop_key="description"``,
    and BOTH ``old_value`` / ``new_value`` store the FULL text (per
    Tracker_Description_Versioning Section 3 — never truncated).

    ``property`` values:
    - ``"attr"``       — standard issue field (status_id, subject, description, …)
    - ``"cf"``         — imported custom field; ``prop_key`` is the metadata key, values are text
    - ``"cf_user"``    — imported custom field naming a person: values are user ids
    - ``"cf_version"`` — imported custom field naming a version: values are version ids
    - ``"attachment"`` — file attached or removed (see :data:`ATTACHMENT_DETAIL`)
    - ``"relation"``   — issue relation added or removed
    - ``"recurring"``  — issue generated from a recurring pattern
    - ``"sprint"``     — the issue's sprint was started or completed (see :data:`SPRINT_DETAIL`)
    - ``"schedule"``   — moved by a scheduling cascade (see :data:`SCHEDULE_DETAIL`)
    - ``"relation_delay"`` — a ``precedes`` relation's delay changed (see :data:`RELATION_DELAY_DETAIL`)

    A ``cf_user`` / ``cf_version`` value that is not an id is the source's text
    for a record that was not imported, shown as stored.
    """

    __tablename__ = "journal_details"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)

    journal_id: Mapped[int] = mapped_column(
        ForeignKey("journals.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    property: Mapped[str] = mapped_column(String(30), nullable=False)
    prop_key: Mapped[str] = mapped_column(String(255), nullable=False)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------

    journal = relationship("Journal", back_populates="details", lazy="raise")

    def __repr__(self) -> str:
        return f"<JournalDetail id={self.id} journal_id={self.journal_id} prop={self.property!r} key={self.prop_key!r}>"
