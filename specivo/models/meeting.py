"""Meetings: a dated event of one project with participants, attached to issues and wiki pages.

A meeting has a number within its project (``meeting:ACME/12``), a start and
an optional end with the time zone it was planned in, a visibility, and the
people who take part. Transcripts, speakers, media, series and proposals build
on this table; the columns they need that belong to the meeting itself
(``series_id`` and ``occurrence_at`` for an occurrence of a meeting series,
``specivo.models.meeting_series``; the media columns, ``transcript_status``,
``verified_*``) live here.
The transcript itself is in ``specivo.conversations.models.passage``; the meeting keeps
``passage_sequence`` (the last passage number handed out) and
``transcript_warning_counts`` (the parser's warnings by code).

Who may open a meeting is decided in one place,
``specivo.services.meeting_visibility`` (``visible_meetings_clause``), and
every read goes through it.

Tables
------
``meetings``
    The meeting. ``visibility`` is ``project`` (members whose role has
    ``view_meetings``) or ``participants`` (of those, only its user
    participants and its author; administrators always). ``lock_version``
    guards edits.
``meeting_participants``
    Who was invited or present: exactly one of a user or an external
    participant per row, with ``role`` ``organizer`` or ``attendee``. Rows
    stay when the user leaves the project; they grant nothing by themselves.
``external_participants``
    Named people without an account, per project, matched by name ignoring
    case among the people a reader may see. They never get access to anything.
``meeting_links``
    The meeting attached to an issue or a wiki page (exactly one target),
    once per target, with the provenance of whoever attached it.

Participants, external participants and links carry ``ProvenanceMixin``: who
created them, through which key and on whose behalf.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.core.constants import EXTERNAL_NAME_MAX, MEDIA_PLAYABLE_VALUES, MEDIA_PROBE_STATUSES
from specivo.models.base import Base, LockVersionMixin, TimestampMixin
from specivo.models.provenance import ORIGINS, ProvenanceMixin, provenance_table_args

MODULE_MEETINGS = "meetings"

STATUS_SCHEDULED = "scheduled"
STATUS_HELD = "held"
STATUS_CANCELLED = "cancelled"
STATUSES: tuple[str, ...] = (STATUS_SCHEDULED, STATUS_HELD, STATUS_CANCELLED)

TRANSCRIPT_NONE = "none"
TRANSCRIPT_IMPORTED = "imported"
TRANSCRIPT_VERIFIED = "verified"
TRANSCRIPT_STATUSES: tuple[str, ...] = (TRANSCRIPT_NONE, TRANSCRIPT_IMPORTED, TRANSCRIPT_VERIFIED)

VISIBILITY_PROJECT = "project"
VISIBILITY_PARTICIPANTS = "participants"
VISIBILITIES: tuple[str, ...] = (VISIBILITY_PROJECT, VISIBILITY_PARTICIPANTS)

ROLE_ORGANIZER = "organizer"
ROLE_ATTENDEE = "attendee"
PARTICIPANT_ROLES: tuple[str, ...] = (ROLE_ORGANIZER, ROLE_ATTENDEE)

TITLE_MAX = 255
LOCATION_MAX = 500
TIMEZONE_MAX = 64
MEDIA_URL_MAX = 2000
EXTERNAL_EMAIL_MAX = 320
EXTERNAL_ORGANISATION_MAX = 200


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


#: Check constraint SQL, shared by the models and the migration.
STATUS_CHECK_SQL = _in("status", STATUSES)
TRANSCRIPT_STATUS_CHECK_SQL = _in("transcript_status", TRANSCRIPT_STATUSES)
VISIBILITY_CHECK_SQL = _in("visibility", VISIBILITIES)
PARTICIPANT_ROLE_CHECK_SQL = _in("role", PARTICIPANT_ROLES)
TIMES_CHECK_SQL = "ends_at IS NULL OR ends_at >= starts_at"
MEDIA_PROBE_STATUS_CHECK_SQL = "media_probe_status IS NULL OR " + _in("media_probe_status", MEDIA_PROBE_STATUSES)
MEDIA_PLAYABLE_CHECK_SQL = "media_playable IS NULL OR " + _in("media_playable", MEDIA_PLAYABLE_VALUES)
MEDIA_DURATION_CHECK_SQL = "media_duration_ms IS NULL OR media_duration_ms >= 0"
SUMMARY_ORIGIN_CHECK_SQL = "summary_origin IS NULL OR " + _in("summary_origin", ORIGINS)
ONE_PERSON_CHECK_SQL = "num_nonnulls(user_id, external_participant_id) = 1"
ONE_TARGET_CHECK_SQL = "num_nonnulls(target_issue_id, target_wiki_page_id) = 1"

#: Nullable foreign keys of ``meetings``, each with a partial index (most rows hold none).
MEETING_OPTIONAL_FKS: tuple[str, ...] = (
    "fixed_version_id",
    "sprint_id",
    "media_attachment_id",
    "media_original_attachment_id",
    "media_deleted_by_id",
    "verified_by_id",
    "author_id",
    "summary_by_id",
    "summary_on_behalf_of_id",
    "summary_confirmed_by_id",
)


class Meeting(Base, TimestampMixin, LockVersionMixin):
    """One meeting of a project; see the module docstring."""

    __tablename__ = "meetings"

    __table_args__ = (
        UniqueConstraint("project_id", "number", name="uq_meetings_project_number"),
        Index(
            "uq_meetings_series_occurrence",
            "series_id",
            "occurrence_at",
            unique=True,
            postgresql_where=text("series_id IS NOT NULL"),
        ),
        CheckConstraint(STATUS_CHECK_SQL, name="ck_meetings_status"),
        CheckConstraint(TRANSCRIPT_STATUS_CHECK_SQL, name="ck_meetings_transcript_status"),
        CheckConstraint(VISIBILITY_CHECK_SQL, name="ck_meetings_visibility"),
        CheckConstraint(TIMES_CHECK_SQL, name="ck_meetings_times"),
        CheckConstraint(MEDIA_PROBE_STATUS_CHECK_SQL, name="ck_meetings_media_probe_status"),
        CheckConstraint(MEDIA_PLAYABLE_CHECK_SQL, name="ck_meetings_media_playable"),
        CheckConstraint(MEDIA_DURATION_CHECK_SQL, name="ck_meetings_media_duration"),
        CheckConstraint("number > 0", name="ck_meetings_number"),
        CheckConstraint(SUMMARY_ORIGIN_CHECK_SQL, name="ck_meetings_summary_origin"),
        UniqueConstraint("conversation_id", name="uq_meetings_conversation_id"),
        # The list of a project, by date.
        Index("ix_meetings_project_starts_at", "project_id", "starts_at"),
        *(
            Index(f"ix_meetings_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))
            for column in MEETING_OPTIONAL_FKS
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    # The series the meeting is an occurrence of (``models.meeting_series``); kept when the series is deleted.
    series_id: Mapped[int | None] = mapped_column(ForeignKey("meeting_series.id", ondelete="SET NULL"), nullable=True)
    occurrence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    title: Mapped[str] = mapped_column(String(TITLE_MAX), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The IANA zone the meeting was planned in; times are stored in UTC.
    timezone: Mapped[str] = mapped_column(String(TIMEZONE_MAX), nullable=False, server_default=text("'UTC'"))
    location: Mapped[str | None] = mapped_column(String(LOCATION_MAX), nullable=True)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=STATUS_SCHEDULED, server_default=text(f"'{STATUS_SCHEDULED}'")
    )
    transcript_status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=TRANSCRIPT_NONE, server_default=text(f"'{TRANSCRIPT_NONE}'")
    )
    visibility: Mapped[str] = mapped_column(
        String(12), nullable=False, default=VISIBILITY_PROJECT, server_default=text(f"'{VISIBILITY_PROJECT}'")
    )
    agenda: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Who wrote the summary: an accepted proposal's origin (``agent``, ``llm``), its proposer and the person
    # acted for, and who accepted it (``meeting_proposals`` holds the whole record). All null for none.
    summary_origin: Mapped[str | None] = mapped_column(String(12), nullable=True)
    summary_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    summary_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    summary_confirmed_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    fixed_version_id: Mapped[int | None] = mapped_column(ForeignKey("versions.id", ondelete="SET NULL"), nullable=True)
    sprint_id: Mapped[int | None] = mapped_column(ForeignKey("sprints.id", ondelete="SET NULL"), nullable=True)
    media_attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
    )
    # The uploaded original kept next to a playback copy the speech service made (project setting
    # ``speech.playback_copy`` = ``keep_original``); deleted with the recording, never served.
    media_original_attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
    )
    media_url: Mapped[str | None] = mapped_column(String(MEDIA_URL_MAX), nullable=True)
    media_offset_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    media_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    media_deleted_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # The recording's technical metadata, read with ffprobe after each upload (``meeting_media_probe``);
    # all null without an uploaded recording.
    media_probe_status: Mapped[str | None] = mapped_column(String(12), nullable=True)
    media_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    media_probe: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    media_playable: Mapped[str | None] = mapped_column(String(8), nullable=True)
    verified_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # The meeting's conversation in schema ``conv`` (no foreign key across the schemas).
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Warning counts of the transcript's imports by parser code (a replace resets them, an append adds).
    transcript_warning_counts: Mapped[dict[str, int] | None] = mapped_column(JSONB, nullable=True)

    def __repr__(self) -> str:
        return f"<Meeting id={self.id} project_id={self.project_id} number={self.number}>"


class ExternalParticipant(Base, TimestampMixin, ProvenanceMixin):
    """A named person without an account, in one project; never granted anything."""

    __tablename__ = "external_participants"

    __table_args__ = (
        # Not unique: a namesake hidden from the writer gets a row of its own (external_participant_service).
        Index("ix_external_participants_project_name", "project_id", func.lower(text("name"))),
        Index("ix_external_participants_client_id", "client_id", postgresql_where=text("client_id IS NOT NULL")),
        CheckConstraint("length(btrim(name)) > 0", name="ck_external_participants_name"),
        *provenance_table_args("external_participants"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(EXTERNAL_NAME_MAX), nullable=False)
    email: Mapped[str | None] = mapped_column(String(EXTERNAL_EMAIL_MAX), nullable=True)
    organisation: Mapped[str | None] = mapped_column(String(EXTERNAL_ORGANISATION_MAX), nullable=True)
    #: The client the person belongs to; counts only while that client is linked to the project.
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), nullable=True)


class MeetingParticipant(Base, ProvenanceMixin):
    """A user or an external participant of a meeting (exactly one)."""

    __tablename__ = "meeting_participants"

    __table_args__ = (
        CheckConstraint(ONE_PERSON_CHECK_SQL, name="ck_meeting_participants_one_person"),
        CheckConstraint(PARTICIPANT_ROLE_CHECK_SQL, name="ck_meeting_participants_role"),
        Index("ix_meeting_participants_meeting_id", "meeting_id"),
        Index(
            "uq_meeting_participants_meeting_user",
            "meeting_id",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
        Index(
            "uq_meeting_participants_meeting_external",
            "meeting_id",
            "external_participant_id",
            unique=True,
            postgresql_where=text("external_participant_id IS NOT NULL"),
        ),
        Index("ix_meeting_participants_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
        Index(
            "ix_meeting_participants_external_participant_id",
            "external_participant_id",
            postgresql_where=text("external_participant_id IS NOT NULL"),
        ),
        *provenance_table_args("meeting_participants"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    external_participant_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_participants.id", ondelete="CASCADE"), nullable=True
    )
    role: Mapped[str] = mapped_column(
        String(12), nullable=False, default=ROLE_ATTENDEE, server_default=text(f"'{ROLE_ATTENDEE}'")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MeetingLink(Base, ProvenanceMixin):
    """The meeting attached to one issue or one wiki page."""

    __tablename__ = "meeting_links"

    __table_args__ = (
        CheckConstraint(ONE_TARGET_CHECK_SQL, name="ck_meeting_links_one_target"),
        Index("ix_meeting_links_meeting_id", "meeting_id"),
        Index(
            "uq_meeting_links_meeting_issue",
            "meeting_id",
            "target_issue_id",
            unique=True,
            postgresql_where=text("target_issue_id IS NOT NULL"),
        ),
        Index(
            "uq_meeting_links_meeting_wiki_page",
            "meeting_id",
            "target_wiki_page_id",
            unique=True,
            postgresql_where=text("target_wiki_page_id IS NOT NULL"),
        ),
        Index(
            "ix_meeting_links_target_issue_id", "target_issue_id", postgresql_where=text("target_issue_id IS NOT NULL")
        ),
        Index(
            "ix_meeting_links_target_wiki_page_id",
            "target_wiki_page_id",
            postgresql_where=text("target_wiki_page_id IS NOT NULL"),
        ),
        *provenance_table_args("meeting_links"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    target_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    target_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
