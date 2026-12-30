"""Passages of a conversation (who, when, what), its speakers and the edit history, in schema ``conv``.

Tables
------
``speakers``
    One row per distinct speaker label of a conversation, as written
    (case-sensitive, ``SPEAKER_00``, "Alex Kim"), with the normalised form for
    matching. A speaker is mapped later to a user or an external participant
    (at most one; plain ids, no foreign key into core); ``mapped_by`` says how.
    In a chat a speaker is one account of the platform (``external_user_id``,
    unique in the conversation), and two of them may share a label;
    ``joined_at`` and ``left_at`` are when it last joined and left the chat.
    ``retired_at`` ends a row when the account's verified link changed: its
    messages stay as they are mapped, and later ones of the account, which may
    be somebody else's by then, get a new row. At most one row of an account
    in a conversation is not retired. ``period_started_at`` is when the link
    had last changed before (NULL: from the account's first message on), so a
    late message finds the row of whoever had the account then.
``passages``
    One passage. ``number`` is stable within its conversation and never
    reused (``conversations.passage_sequence`` hands them out under the
    conversation's row lock, so ``(conversation_id, number)`` is unique by
    construction; a table partitioned by time cannot hold that constraint).
    ``position`` is a meeting's reading order and changes with split, merge
    and replace. ``start_ms`` / ``end_ms`` are offsets into the media;
    ``occurred_at`` is the absolute time (a meeting's start plus
    ``start_ms``). ``text`` is plain text, never rendered as HTML.
    An ingested message keeps its id and version at the source
    (``external_id``, ``source_version``), the message it answers
    (``reply_to_external_id`` as sent, ``reply_to_number`` once that message
    is known), whether its text was cut (``truncated``) and the batch that
    stored it (``ingest_batch_id``, an id of the monthly ``ingest_batches``).
    ``state`` ``deleted``: a tombstone, whose text reads :data:`DELETED_PLACEHOLDER`.
    Attachments and reactions: :mod:`specivo.conversations.models.message`.
``passage_revisions``
    Every change to a transcript, one row each, with who made it. ``seq``
    is the order of the history; ids are built from the passage's time and
    do not sort by when the change was made.
``passage_redactions`` and ``passage_revision_originals``
    The text a redaction hid (:mod:`specivo.conversations.services.transcript_redaction`).
    The placeholder is what ``passages`` and ``passage_revisions`` store; the
    hidden text lives only in these two tables. A purge removes it from them
    too (``purged_at``, ``purged_by_id``): then nobody can read it any more.

Keys and partitions
-------------------
``passages`` and the three history tables have the primary key ``(kind,
id)`` with a UUID v7 ``id`` (:mod:`specivo.conversations.ids`), and are
partitioned by ``LIST (kind)`` and then by ``RANGE (id)`` per month, with a
default partition per kind. A passage's id comes from its ``occurred_at``; a
revision's from the time of the passage it concerns (the conversation's base
time when there is none); a redaction's from its revision's. So the rows of
one month of one kind sit in sibling partitions that are dropped together.
``(conversation_id, kind)`` references ``conversations (id, kind)``, so a
passage cannot carry another kind than its conversation, and a
conversation's delete cascades only into its own kind's partitions.

Who may read any of this is the owner's rule (for a meeting
``specivo.services.meeting_visibility``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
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
    "unredact",
)

TEXT_ORIGINS: tuple[str, ...] = ("typed", "transcription", "caption", "system")
STATE_LIVE = "live"
STATE_DELETED = "deleted"
PASSAGE_STATES: tuple[str, ...] = (STATE_LIVE, STATE_DELETED)

#: What a reader sees in place of redacted text, in a passage and in its history. Stored, never translated.
REDACTED_PLACEHOLDER = "[redacted]"
#: What a deleted message, and the texts of its history, read. Stored, never translated.
DELETED_PLACEHOLDER = "[deleted]"
#: What the words of a person whose data was erased read, here and in the issues they were copied into.
ERASED_PLACEHOLDER = "[erased]"
#: The name of a person whose data was erased. Stored, never translated.
ERASED_PERSON = "Erased person"
#: Keys of ``passage_revisions.details`` that hold transcript text (split: the second part; merge: the second text).
REVISION_TEXT_DETAIL_KEYS: tuple[str, ...] = ("second_text", "merged_text")

#: Check constraint SQL, shared by the models and the migrations.
PASSAGE_TIMES_CHECK_SQL = "end_ms IS NULL OR start_ms IS NULL OR end_ms >= start_ms"
PASSAGE_START_CHECK_SQL = "start_ms IS NULL OR start_ms >= 0"
PASSAGE_POSITION_CHECK_SQL = "position IS NULL OR position > 0"
MEETING_POSITION_CHECK_SQL = "kind <> 'meeting' OR position IS NOT NULL"
SPEAKER_ONE_PERSON_CHECK_SQL = "num_nonnulls(user_id, external_participant_id) <= 1"
MAPPED_BY_CHECK_SQL = "mapped_by IS NULL OR " + in_list("mapped_by", MAPPED_BY)
REVISION_ACTION_CHECK_SQL = in_list("action", REVISION_ACTIONS)
#: A span redaction has both offsets and its text, in order; a history-only or a purged one has none of them.
REDACTION_SPAN_CHECK_SQL = (
    '(start IS NULL AND "end" IS NULL AND text IS NULL) OR '
    '(purged_at IS NULL AND start IS NOT NULL AND "end" IS NOT NULL AND text IS NOT NULL '
    'AND start >= 0 AND "end" > start)'
)
#: Only a purge names who purged (until that account is deleted), and it leaves no attachment text.
REDACTION_PURGED_CHECK_SQL = "CASE WHEN purged_at IS NULL THEN purged_by_id IS NULL ELSE attachments IS NULL END"

#: Partitioning of the passage tables: by kind, then by month of the UUID v7 id.
LIST_BY_KIND = "LIST (kind)"


def _conversation_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["conversation_id", "kind"],
        [f"{SCHEMA}.conversations.id", f"{SCHEMA}.conversations.kind"],
        ondelete="CASCADE",
        name=f"fk_{table}_conversation",
    )


def normalize_label(label: str) -> str:
    """The form of a speaker label used for matching: case-folded, whitespace collapsed.

    Case folding can lengthen a label ("ß" becomes "ss"), so the result is cut
    to the column's length.
    """
    return " ".join(label.split()).casefold()[:TRANSCRIPT_MAX_SPEAKER_CHARS]


class Speaker(Base, TimestampMixin):
    """A speaker label of one conversation; see the module docstring."""

    __tablename__ = "speakers"
    __table_args__ = (
        Index(
            "uq_speakers_conversation_label",
            "conversation_id",
            "label",
            unique=True,
            postgresql_where=text("external_user_id IS NULL"),
        ),
        Index(
            "uq_speakers_conversation_external_user",
            "conversation_id",
            "external_user_id",
            unique=True,
            postgresql_where=text("external_user_id IS NOT NULL AND retired_at IS NULL"),
        ),
        Index("ix_speakers_conversation_normalized", "conversation_id", "label_normalized"),
        Index("ix_speakers_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
        Index(
            "ix_speakers_external_participant_id",
            "external_participant_id",
            postgresql_where=text("external_participant_id IS NOT NULL"),
        ),
        CheckConstraint(SPEAKER_ONE_PERSON_CHECK_SQL, name="ck_speakers_one_person"),
        CheckConstraint(MAPPED_BY_CHECK_SQL, name="ck_speakers_mapped_by"),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index("ix_speakers_mapped_by_id", "mapped_by_id", postgresql_where=text("mapped_by_id IS NOT NULL")),
        Index(
            "ix_speakers_mapped_on_behalf_of_id",
            "mapped_on_behalf_of_id",
            postgresql_where=text("mapped_on_behalf_of_id IS NOT NULL"),
        ),
        Index(
            "ix_speakers_mapped_via_api_key_id",
            "mapped_via_api_key_id",
            postgresql_where=text("mapped_via_api_key_id IS NOT NULL"),
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(String(TRANSCRIPT_MAX_SPEAKER_CHARS), nullable=False)
    label_normalized: Mapped[str] = mapped_column(String(TRANSCRIPT_MAX_SPEAKER_CHARS), nullable=False)
    external_user_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_bot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    external_participant_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mapped_by: Mapped[str | None] = mapped_column(String(12), nullable=True)
    mapped_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mapped_via_api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    mapped_on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    period_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Passage(Base, TimestampMixin, LockVersionMixin):
    """One passage of a conversation; see the module docstring."""

    __tablename__ = "passages"
    __table_args__ = (
        _conversation_fk("passages"),
        CheckConstraint(PASSAGE_TIMES_CHECK_SQL, name="ck_passages_times"),
        CheckConstraint(PASSAGE_START_CHECK_SQL, name="ck_passages_start"),
        CheckConstraint("number > 0", name="ck_passages_number"),
        CheckConstraint(PASSAGE_POSITION_CHECK_SQL, name="ck_passages_position"),
        CheckConstraint(MEETING_POSITION_CHECK_SQL, name="ck_passages_meeting_position"),
        CheckConstraint(in_list("text_origin", TEXT_ORIGINS), name="ck_passages_text_origin"),
        CheckConstraint(in_list("state", PASSAGE_STATES), name="ck_passages_state"),
        Index("ix_passages_conversation_number", "conversation_id", "number"),
        Index(
            "ix_passages_conversation_position",
            "conversation_id",
            "position",
            postgresql_where=text("position IS NOT NULL"),
        ),
        # A chat is read in the order of its messages' times.
        Index("ix_passages_conversation_occurred", "conversation_id", "occurred_at", "number"),
        # Answers whose message has not arrived yet, found when it does.
        Index(
            "ix_passages_open_replies",
            "conversation_id",
            "reply_to_external_id",
            postgresql_where=text("reply_to_external_id IS NOT NULL AND reply_to_number IS NULL"),
        ),
        Index("ix_passages_speaker_id", "speaker_id", postgresql_where=text("speaker_id IS NOT NULL")),
        Index("ix_passages_thread_id", "thread_id", postgresql_where=text("thread_id IS NOT NULL")),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    speaker_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.speakers.id", ondelete="SET NULL"), nullable=True
    )
    # The thread of a chat message; None in a meeting and outside any thread.
    thread_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.threads.id", ondelete="SET NULL", name="fk_passages_thread"), nullable=True
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    start_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text_origin: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(8), nullable=False, default=STATE_LIVE, server_default=text("'live'"))
    external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    reply_to_external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    reply_to_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    ingest_batch_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)


class PassageRevision(Base):
    """One change to a conversation's transcript; see the module docstring."""

    __tablename__ = "passage_revisions"
    __table_args__ = (
        _conversation_fk("passage_revisions"),
        CheckConstraint(REVISION_ACTION_CHECK_SQL, name="ck_passage_revisions_action"),
        Index("ix_passage_revisions_conversation_seq", "conversation_id", "seq"),
        Index(
            "ix_passage_revisions_conversation_number",
            "conversation_id",
            "passage_number",
            "seq",
            postgresql_where=text("passage_number IS NOT NULL"),
        ),
        Index(
            "ix_passage_revisions_old_speaker_id", "old_speaker_id", postgresql_where=text("old_speaker_id IS NOT NULL")
        ),
        Index(
            "ix_passage_revisions_new_speaker_id", "new_speaker_id", postgresql_where=text("new_speaker_id IS NOT NULL")
        ),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index("ix_passage_revisions_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
        Index(
            "ix_passage_revisions_on_behalf_of_id",
            "on_behalf_of_id",
            postgresql_where=text("on_behalf_of_id IS NOT NULL"),
        ),
        Index("ix_passage_revisions_api_key_id", "api_key_id", postgresql_where=text("api_key_id IS NOT NULL")),
        Index(
            "ix_passage_revisions_agent_session_id",
            "agent_session_id",
            postgresql_where=text("agent_session_id IS NOT NULL"),
        ),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # The order of the history (ids are built from the passage's time, not from when the change was made).
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # None for a change of the whole transcript (import, verify).
    passage_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    old_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    old_speaker_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.speakers.id", ondelete="SET NULL"), nullable=True
    )
    new_speaker_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.speakers.id", ondelete="SET NULL"), nullable=True
    )
    # Numbers a split made or a merge joined; for an import its mode, counts and number range.
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    autonomous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PassageRedaction(Base):
    """One redaction and the text it hid; see the module docstring.

    ``revision_id`` is the ``redact`` row of the history, whose time the id
    shares. ``start`` / ``end`` are code point offsets of the hidden span in
    the passage's text as it was, and ``text`` that span; all three are None
    for a redaction of a passage's history only, of a message without text,
    and after a purge (``purged_at``, ``purged_by_id``: a user id, no foreign
    key into core). ``attachments``: the names and texts it hid of a message's
    attachments, a list of ``position``, ``filename`` and ``text``.
    """

    __tablename__ = "passage_redactions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["kind", "revision_id"],
            [f"{SCHEMA}.passage_revisions.kind", f"{SCHEMA}.passage_revisions.id"],
            ondelete="CASCADE",
            name="fk_passage_redactions_revision",
        ),
        CheckConstraint(REDACTION_SPAN_CHECK_SQL, name="ck_passage_redactions_span"),
        CheckConstraint(REDACTION_PURGED_CHECK_SQL, name="ck_passage_redactions_purged"),
        Index("ix_passage_redactions_conversation_id", "conversation_id"),
        Index("ix_passage_redactions_revision", "kind", "revision_id"),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index("ix_passage_redactions_purged_by_id", "purged_by_id", postgresql_where=text("purged_by_id IS NOT NULL")),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # Removed with its revision (cascade), so no foreign key of its own to the conversation.
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    passage_number: Mapped[int] = mapped_column(Integer, nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachments: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purged_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class PassageRevisionOriginal(Base):
    """The text columns of one revision row as they were before a redaction hid them; see the module docstring.

    One row per hidden revision, partitioned by the revision's id: the first
    redaction that hides it keeps its original values. A purge overwrites
    them with what the revision row itself holds (the placeholder), so the
    row stays as the mark that its revision was hidden.
    """

    __tablename__ = "passage_revision_originals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["kind", "revision_id"],
            [f"{SCHEMA}.passage_revisions.kind", f"{SCHEMA}.passage_revisions.id"],
            ondelete="CASCADE",
            name="fk_passage_revision_originals_revision",
        ),
        ForeignKeyConstraint(
            ["kind", "redaction_id"],
            [f"{SCHEMA}.passage_redactions.kind", f"{SCHEMA}.passage_redactions.id"],
            ondelete="CASCADE",
            name="fk_passage_revision_originals_redaction",
        ),
        Index("ix_passage_revision_originals_redaction", "kind", "redaction_id"),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # Removed with its revision (cascade), so no foreign key of its own to the conversation.
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    redaction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    old_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
