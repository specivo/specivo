"""Passages: numbered stretches of a source (who, when, what), the speakers of a transcript and its edit history.

The passage table is general on purpose. Today the only container is a
meeting (``meeting_id``); a later chat or email import adds its own container
column and widens ``ck_passages_one_container`` (exactly one container set),
and reuses passages, their links, search and the review tools.

Tables
------
``passages``
    One passage. ``number`` is stable within its container and never reused
    (``meetings.passage_sequence`` hands them out), so the public anchor
    ``meeting:ACME/12#p34`` keeps pointing at the same passage or at nothing.
    ``position`` is the reading order and changes when passages are split,
    merged or replaced. ``start_ms`` / ``end_ms`` are offsets from the start of
    the media; ``occurred_at`` is an absolute time for chat and email (unused
    for meetings). ``text`` is plain text: it is never rendered as HTML or
    Markdown. ``project_id`` is denormalised for search and visibility.
``meeting_speakers``
    One row per distinct speaker label of a meeting's transcript, as written
    (case-sensitive, ``SPEAKER_00``, "Alex Kim"), with the normalised form for
    matching (case-folded, whitespace collapsed). A speaker is mapped later to
    a user or an external participant (at most one); ``mapped_by`` says how.
``passage_revisions``
    Every change to a transcript, one row each: an import, a text edit, a
    split, a merge, a delete, verify. Who did it (``user_id``), through which
    key and agent session, and on whose behalf or autonomously, taken from
    the acting principal.
``passage_redactions`` and ``passage_revision_originals``
    The text a redaction hid (:mod:`specivo.services.transcript_redaction`).
    A redaction writes :data:`REDACTED_PLACEHOLDER` into ``passages.text``
    and into the text columns of the revisions it hides, and keeps what was
    there in these two tables, so every read of ``passages`` and
    ``passage_revisions`` is safe by construction. Only
    ``transcript_redaction`` reads these tables, and it gives their text only
    to a reader allowed to see redacted text.

Who may read any of this is the meeting's rule
(``specivo.services.meeting_visibility``); nothing here is shown to a reader
who may not open the meeting.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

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
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.core.constants import TRANSCRIPT_MAX_SPEAKER_CHARS
from specivo.models.base import Base, LockVersionMixin, TimestampMixin

MAPPED_AUTO = "auto"
MAPPED_PERSON = "person"
MAPPED_SERIES = "series"
MAPPED_AGENT = "agent"
MAPPED_BY: tuple[str, ...] = (MAPPED_AUTO, MAPPED_PERSON, MAPPED_SERIES, MAPPED_AGENT)

ACTION_IMPORT = "import"
REVISION_ACTIONS: tuple[str, ...] = (
    "edit_text",
    "change_speaker",
    "split",
    "merge",
    "delete",
    ACTION_IMPORT,
    "verify",
    "unverify",
    "redact",
)

#: What a reader sees in place of redacted text, in a passage and in its history. Stored, never translated.
REDACTED_PLACEHOLDER = "[redacted]"
#: Keys of ``passage_revisions.details`` that hold transcript text (split: the second part; merge: the second text).
REVISION_TEXT_DETAIL_KEYS: tuple[str, ...] = ("second_text", "merged_text")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


#: Check constraint SQL, shared by the models and the migration.
ONE_CONTAINER_CHECK_SQL = "num_nonnulls(meeting_id) = 1"
PASSAGE_TIMES_CHECK_SQL = "end_ms IS NULL OR start_ms IS NULL OR end_ms >= start_ms"
PASSAGE_START_CHECK_SQL = "start_ms IS NULL OR start_ms >= 0"
SPEAKER_ONE_PERSON_CHECK_SQL = "num_nonnulls(user_id, external_participant_id) <= 1"
MAPPED_BY_CHECK_SQL = "mapped_by IS NULL OR " + _in("mapped_by", MAPPED_BY)
REVISION_ACTION_CHECK_SQL = _in("action", REVISION_ACTIONS)
#: A span redaction has both offsets and its text, in order; a history-only one has none of them.
REDACTION_SPAN_CHECK_SQL = (
    '(start IS NULL AND "end" IS NULL AND text IS NULL) OR '
    '(start IS NOT NULL AND "end" IS NOT NULL AND text IS NOT NULL AND start >= 0 AND "end" > start)'
)

#: Nullable foreign keys of ``meeting_speakers`` and ``passage_revisions``, each with a partial index.
SPEAKER_OPTIONAL_FKS: tuple[str, ...] = (
    "user_id",
    "external_participant_id",
    "mapped_by_id",
    "mapped_via_api_key_id",
    "mapped_on_behalf_of_id",
)
REVISION_OPTIONAL_FKS: tuple[str, ...] = (
    "old_speaker_id",
    "new_speaker_id",
    "user_id",
    "api_key_id",
    "agent_session_id",
    "on_behalf_of_id",
)


def normalize_label(label: str) -> str:
    """The form of a speaker label used for matching: case-folded, whitespace collapsed.

    Case folding can lengthen a label ("ß" becomes "ss"), so the result is cut
    to the column's length.
    """
    return " ".join(label.split()).casefold()[:TRANSCRIPT_MAX_SPEAKER_CHARS]


class MeetingSpeaker(Base, TimestampMixin):
    """A speaker label of one meeting's transcript; see the module docstring."""

    __tablename__ = "meeting_speakers"

    __table_args__ = (
        UniqueConstraint("meeting_id", "label", name="uq_meeting_speakers_meeting_label"),
        Index("ix_meeting_speakers_meeting_normalized", "meeting_id", "label_normalized"),
        CheckConstraint(SPEAKER_ONE_PERSON_CHECK_SQL, name="ck_meeting_speakers_one_person"),
        CheckConstraint(MAPPED_BY_CHECK_SQL, name="ck_meeting_speakers_mapped_by"),
        *(
            Index(f"ix_meeting_speakers_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))
            for column in SPEAKER_OPTIONAL_FKS
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    label: Mapped[str] = mapped_column(String(TRANSCRIPT_MAX_SPEAKER_CHARS), nullable=False)
    label_normalized: Mapped[str] = mapped_column(String(TRANSCRIPT_MAX_SPEAKER_CHARS), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    external_participant_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_participants.id", ondelete="SET NULL"), nullable=True
    )
    mapped_by: Mapped[str | None] = mapped_column(String(12), nullable=True)
    mapped_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    mapped_via_api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    mapped_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class Passage(Base, TimestampMixin, LockVersionMixin):
    """One passage of a container (today: a meeting's transcript); see the module docstring."""

    __tablename__ = "passages"

    __table_args__ = (
        CheckConstraint(ONE_CONTAINER_CHECK_SQL, name="ck_passages_one_container"),
        CheckConstraint(PASSAGE_TIMES_CHECK_SQL, name="ck_passages_times"),
        CheckConstraint(PASSAGE_START_CHECK_SQL, name="ck_passages_start"),
        CheckConstraint("number > 0", name="ck_passages_number"),
        CheckConstraint("position > 0", name="ck_passages_position"),
        UniqueConstraint("meeting_id", "number", name="uq_passages_meeting_number"),
        Index("ix_passages_meeting_position", "meeting_id", "position"),
        Index("ix_passages_project_id", "project_id"),
        Index("ix_passages_speaker_id", "speaker_id", postgresql_where=text("speaker_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int | None] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker_id: Mapped[int | None] = mapped_column(
        ForeignKey("meeting_speakers.id", ondelete="SET NULL"), nullable=True
    )
    start_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)


class PassageRevision(Base):
    """One change to a meeting's transcript; see the module docstring."""

    __tablename__ = "passage_revisions"

    __table_args__ = (
        CheckConstraint(REVISION_ACTION_CHECK_SQL, name="ck_passage_revisions_action"),
        Index("ix_passage_revisions_meeting_created", "meeting_id", "created_at"),
        Index(
            "ix_passage_revisions_meeting_number",
            "meeting_id",
            "passage_number",
            postgresql_where=text("passage_number IS NOT NULL"),
        ),
        *(
            Index(f"ix_passage_revisions_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))
            for column in REVISION_OPTIONAL_FKS
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    # None for a change of the whole transcript (import, verify).
    passage_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    old_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    old_speaker_id: Mapped[int | None] = mapped_column(
        ForeignKey("meeting_speakers.id", ondelete="SET NULL"), nullable=True
    )
    new_speaker_id: Mapped[int | None] = mapped_column(
        ForeignKey("meeting_speakers.id", ondelete="SET NULL"), nullable=True
    )
    # Numbers a split made or a merge joined; for an import its mode, counts and number range.
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    agent_session_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    on_behalf_of_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    autonomous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PassageRedaction(Base):
    """One redaction of a meeting's transcript and the text it hid; see the module docstring.

    ``revision_id`` is the ``redact`` row of the history. ``start`` / ``end``
    are the code point offsets of the hidden span in the passage's text as it
    was, and ``text`` that span; all three are None for a redaction of a
    passage's history only (a passage already deleted or merged away), whose
    earlier text is in ``passage_revision_originals``.
    """

    __tablename__ = "passage_redactions"

    __table_args__ = (
        CheckConstraint(REDACTION_SPAN_CHECK_SQL, name="ck_passage_redactions_span"),
        Index("ix_passage_redactions_meeting_id", "meeting_id"),
        Index("ix_passage_redactions_revision_id", "revision_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    passage_number: Mapped[int] = mapped_column(Integer, nullable=False)
    revision_id: Mapped[int] = mapped_column(ForeignKey("passage_revisions.id", ondelete="CASCADE"), nullable=False)
    start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PassageRevisionOriginal(Base):
    """The text columns of one revision row as they were before a redaction hid them; see the module docstring.

    One row per hidden revision: the first redaction that hides it keeps its
    original values, a later one finds the row already hidden.
    """

    __tablename__ = "passage_revision_originals"

    __table_args__ = (Index("ix_passage_revision_originals_redaction_id", "redaction_id"),)

    revision_id: Mapped[int] = mapped_column(
        ForeignKey("passage_revisions.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    redaction_id: Mapped[int] = mapped_column(ForeignKey("passage_redactions.id", ondelete="CASCADE"), nullable=False)
    old_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
