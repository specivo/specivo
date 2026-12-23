"""Meeting series: a recurring meeting whose occurrences exist as rows only once someone needs one.

A series stores its rule in the shape the DB-free recurrence engine accepts
(``specivo.services.recurrence.spec_from_mapping``): ``recurrence`` holds the
rule parts (``freq``, ``interval``, ``byday``, ...), ``dtstart`` and
``timezone`` the anchor. It does not use ``recurring_patterns``, which is an
issue template; both expand through the same engine.

Occurrences are virtual: a ``meetings`` row (``series_id``,
``occurrence_at``) is created when someone prepares, imports into or cancels
one, at most once per occurrence (``uq_meetings_series_occurrence``).

Tables
------
``meeting_series``
    The series: name, the title, duration, location and visibility its
    meetings get, the rule, ``enabled``, the author. ``visibility`` works as
    on meetings: ``participants`` restricts the series to its user
    participants and its author (administrators always).
``meeting_series_participants``
    The people each new meeting of the series starts with: a user or an
    external participant (exactly one), with a role.
``meeting_series_topics``
    Standing topics: issues that are on the agenda of every meeting while open.
``meeting_series_speakers``
    The series' speaker memory: a normalised transcript label mapped by hand
    in one meeting of the series, and the person it named, so the next
    import maps it as ``series``.

Participants, topics and remembered speakers carry ``ProvenanceMixin``.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, LockVersionMixin, TimestampMixin
from specivo.models.meeting import (
    LOCATION_MAX,
    ONE_PERSON_CHECK_SQL,
    PARTICIPANT_ROLE_CHECK_SQL,
    ROLE_ATTENDEE,
    TIMEZONE_MAX,
    TITLE_MAX,
    VISIBILITY_CHECK_SQL,
    VISIBILITY_PROJECT,
)
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

if TYPE_CHECKING:
    from sqlalchemy.engine.default import DefaultExecutionContext

NAME_MAX = 255
#: The longest meeting a series makes, in minutes (a day).
DURATION_MAX_MINUTES = 1440
#: The longest normalised label the memory keeps (the speaker label's own limit).
LABEL_MAX = 200

DURATION_CHECK_SQL = f"duration_minutes BETWEEN 1 AND {DURATION_MAX_MINUTES}"


class MeetingSeries(Base, TimestampMixin, LockVersionMixin):
    """A recurring meeting of a project; see the module docstring."""

    __tablename__ = "meeting_series"

    __table_args__ = (
        CheckConstraint(VISIBILITY_CHECK_SQL, name="ck_meeting_series_visibility"),
        CheckConstraint(DURATION_CHECK_SQL, name="ck_meeting_series_duration"),
        CheckConstraint("length(btrim(name)) > 0", name="ck_meeting_series_name"),
        Index("ix_meeting_series_project_id", "project_id"),
        Index("ix_meeting_series_author_id", "author_id", postgresql_where=text("author_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(NAME_MAX), nullable=False)
    # The title each new meeting of the series gets.
    title: Mapped[str] = mapped_column(String(TITLE_MAX), nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    location: Mapped[str | None] = mapped_column(String(LOCATION_MAX), nullable=True)
    # The anchor of the rule: an instant, read as wall-clock time in ``timezone`` by the engine.
    dtstart: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timezone: Mapped[str] = mapped_column(String(TIMEZONE_MAX), nullable=False)
    # The rule parts in the shape ``recurrence.spec_from_mapping`` accepts (without dtstart and timezone).
    recurrence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    visibility: Mapped[str] = mapped_column(
        String(12), nullable=False, default=VISIBILITY_PROJECT, server_default=text(f"'{VISIBILITY_PROJECT}'")
    )
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    def __repr__(self) -> str:
        return f"<MeetingSeries id={self.id} project_id={self.project_id}>"


class MeetingSeriesParticipant(Base, ProvenanceMixin):
    """A user or an external participant every new meeting of the series starts with."""

    __tablename__ = "meeting_series_participants"

    __table_args__ = (
        CheckConstraint(ONE_PERSON_CHECK_SQL, name="ck_meeting_series_participants_one_person"),
        CheckConstraint(PARTICIPANT_ROLE_CHECK_SQL, name="ck_meeting_series_participants_role"),
        Index("ix_meeting_series_participants_series_id", "series_id"),
        Index(
            "uq_meeting_series_participants_series_user",
            "series_id",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
        Index(
            "uq_meeting_series_participants_series_external",
            "series_id",
            "external_participant_id",
            unique=True,
            postgresql_where=text("external_participant_id IS NOT NULL"),
        ),
        Index("ix_meeting_series_participants_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
        Index(
            "ix_meeting_series_participants_external_participant_id",
            "external_participant_id",
            postgresql_where=text("external_participant_id IS NOT NULL"),
        ),
        *provenance_table_args("meeting_series_participants"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("meeting_series.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    external_participant_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_participants.id", ondelete="CASCADE"), nullable=True
    )
    role: Mapped[str] = mapped_column(
        String(12), nullable=False, default=ROLE_ATTENDEE, server_default=text(f"'{ROLE_ATTENDEE}'")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MeetingSeriesTopic(Base, ProvenanceMixin):
    """A standing topic: an issue on the agenda of every meeting of the series while it is open."""

    __tablename__ = "meeting_series_topics"

    __table_args__ = (
        UniqueConstraint("series_id", "issue_id", name="uq_meeting_series_topics_series_issue"),
        Index("ix_meeting_series_topics_issue_id", "issue_id"),
        *provenance_table_args("meeting_series_topics"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("meeting_series.id", ondelete="CASCADE"), nullable=False)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


def _normalised_label(context: DefaultExecutionContext) -> str:
    return str(context.get_current_parameters().get("label_normalized") or "")


class MeetingSeriesSpeaker(Base, ProvenanceMixin):
    """The series' memory of one speaker label: the person a hand mapping named last."""

    __tablename__ = "meeting_series_speakers"

    __table_args__ = (
        UniqueConstraint("series_id", "label_normalized", name="uq_meeting_series_speakers_series_label"),
        CheckConstraint(ONE_PERSON_CHECK_SQL, name="ck_meeting_series_speakers_one_person"),
        Index("ix_meeting_series_speakers_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
        Index(
            "ix_meeting_series_speakers_external_participant_id",
            "external_participant_id",
            postgresql_where=text("external_participant_id IS NOT NULL"),
        ),
        *provenance_table_args("meeting_series_speakers"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("meeting_series.id", ondelete="CASCADE"), nullable=False)
    label_normalized: Mapped[str] = mapped_column(String(LABEL_MAX), nullable=False)
    #: The label as first heard (written in the first hand mapping); matching uses ``label_normalized`` only.
    #: A row written without one shows its normalised label.
    display_label: Mapped[str] = mapped_column(String(LABEL_MAX), nullable=False, default=_normalised_label)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    external_participant_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_participants.id", ondelete="CASCADE"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
