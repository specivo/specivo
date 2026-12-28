"""Conversations: the one container of numbered passages, and who may open one.

All tables of this package live in the PostgreSQL schema ``conv``. Ids of
core rows (``project_id``, ``user_id``) are plain columns: no foreign key
crosses between ``conv`` and ``public``, in either direction.

``conversations``
    One container per meeting or chat (mail later). ``number`` is per
    project and kind; a meeting's conversation takes the meeting's number, so
    ``meeting:ACME/12`` is conversation 12 of kind ``meeting``.
    ``passage_sequence`` is the last passage number handed out (numbers are
    never reused). ``access`` is ``project`` or ``members``.
``conversation_members``
    Who may open a ``members`` conversation. For a meeting it mirrors the user
    participants (``member``) and the author (``owner``), origin
    ``meeting_roster``, written in the same transaction as every roster or
    visibility change (``MeetingService.sync_conversation_access``). A chat
    owns its members (origin ``person``; ``services/chat_service.py``).
``project_counters``
    The next number per project and kind, for kinds without a core row.
``threads``
    A topic, a reply thread or a mail thread, by its id at the source.
``message_keys``
    The idempotency ledger of external message ids
    (:mod:`~specivo.conversations.services.ingest`); hash partitioned by
    ``conversation_id`` into 16 parts. ``state`` ``deleted``: the source, or a
    person here, deleted the message, and nothing sent later brings it back;
    without a ``number`` the delete came before the message.

A chat that a bot service feeds names its source and its id there
(``source_id``, ``external_chat_id``); ``source_facts`` is what the source
says about it (title, type, ``can_read_all``, member count), ``cursors`` the
bot's own reading positions, ``ingest_totals`` how many events ended how
since it was connected, and ``history_starts_at`` the time of the first
message there can be: when the chat was connected, or its oldest message.

``notice_*`` is the recording notice its bot posted last, ``first_notice_at``
when it posted the first one; all NULL while nobody there was told
(:mod:`~specivo.conversations.services.chat_notice`).

Retention (:mod:`~specivo.conversations.services.retention`):
``conversation_retention_days`` keeps a chat's messages for a shorter time
than the instance does; ``legal_hold`` keeps everything, whatever the
settings say; ``retention_floor`` is the time before which messages were
deleted and none is stored again, and only moves forward.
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
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, LockVersionMixin, TimestampMixin

SCHEMA = "conv"

KIND_MEETING = "meeting"
KIND_CHAT = "chat"
KIND_EMAIL = "email"
KINDS: tuple[str, ...] = (KIND_MEETING, KIND_CHAT, KIND_EMAIL)

ACCESS_PROJECT = "project"
ACCESS_MEMBERS = "members"
ACCESSES: tuple[str, ...] = (ACCESS_PROJECT, ACCESS_MEMBERS)

STATUS_PENDING = "pending"
STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_ARCHIVED = "archived"
STATUSES: tuple[str, ...] = (STATUS_PENDING, STATUS_ACTIVE, STATUS_PAUSED, STATUS_ARCHIVED)

ROLE_OWNER = "owner"
ROLE_MEMBER = "member"
MEMBER_ROLES: tuple[str, ...] = (ROLE_OWNER, ROLE_MEMBER)

ORIGIN_PERSON = "person"
ORIGIN_VERIFIED_IDENTITY = "verified_identity"
ORIGIN_MEETING_ROSTER = "meeting_roster"
MEMBER_ORIGINS: tuple[str, ...] = (ORIGIN_PERSON, ORIGIN_VERIFIED_IDENTITY, ORIGIN_MEETING_ROSTER)

#: Raise it when chunks are made differently: the backfill then indexes every conversation again. A new
#: conversation starts with it, because the hooks index each passage it gets.
SEARCH_INDEX_VERSION = 1

#: Hash partitions of ``message_keys``.
MESSAGE_KEY_PARTS = 16


def in_list(column: str, values: tuple[str, ...]) -> str:
    """``column IN ('a', 'b')``: check constraint SQL shared by the models and the migrations."""
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


#: In ``source_facts``: the title was a person's name and they were erased; the bot's title is not taken any more.
FACT_TITLE_ERASED = "title_erased"


class Conversation(Base, TimestampMixin, LockVersionMixin):
    """One conversation; see the module docstring."""

    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("project_id", "kind", "number", name="uq_conversations_project_kind_number"),
        # The target of the (conversation_id, kind) foreign keys of the passage tables.
        UniqueConstraint("id", "kind", name="uq_conversations_id_kind"),
        UniqueConstraint("source_id", "external_chat_id", name="uq_conversations_source_chat"),
        CheckConstraint(in_list("kind", KINDS), name="ck_conversations_kind"),
        CheckConstraint(in_list("access", ACCESSES), name="ck_conversations_access"),
        CheckConstraint(in_list("status", STATUSES), name="ck_conversations_status"),
        CheckConstraint("number > 0", name="ck_conversations_number"),
        CheckConstraint("passage_sequence >= 0", name="ck_conversations_passage_sequence"),
        CheckConstraint(
            "num_nulls(notice_language, notice_version, notice_posted_at, notice_external_id, first_notice_at)"
            " IN (0, 5)",
            name="ck_conversations_notice",
        ),
        CheckConstraint("conversation_retention_days > 0", name="ck_conversations_retention_days"),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index("ix_conversations_author_id", "author_id", postgresql_where=text("author_id IS NOT NULL")),
        Index("ix_conversations_client_id", "client_id", postgresql_where=text("client_id IS NOT NULL")),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    # NULL for a meeting: its title stays on the meeting.
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    access: Mapped[str] = mapped_column(
        String(8), nullable=False, default=ACCESS_PROJECT, server_default=text(f"'{ACCESS_PROJECT}'")
    )
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="active", server_default=text("'active'"))
    author_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The client a chat is held with, a soft reference; nothing writes it until clients exist.
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    passage_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.sources.id", name="fk_conversations_source"), nullable=True
    )
    external_chat_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_facts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    history_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cursors: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    ingest_totals: Mapped[dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    notice_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    notice_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notice_posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notice_pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    notice_external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    first_notice_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conversation_retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    legal_hold: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    retention_floor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The rules its search chunks were made by; another number has the backfill index it again.
    search_index_version: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=SEARCH_INDEX_VERSION, server_default=text("0")
    )

    def __repr__(self) -> str:
        return f"<Conversation id={self.id} kind={self.kind} project_id={self.project_id} number={self.number}>"


class ConversationMember(Base):
    """One person who may open a ``members`` conversation."""

    __tablename__ = "conversation_members"
    __table_args__ = (
        UniqueConstraint("conversation_id", "user_id", name="uq_conversation_members_conversation_user"),
        Index("ix_conversation_members_user_id", "user_id"),
        CheckConstraint(in_list("role", MEMBER_ROLES), name="ck_conversation_members_role"),
        CheckConstraint(in_list("origin", MEMBER_ORIGINS), name="ck_conversation_members_origin"),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index("ix_conversation_members_added_by_id", "added_by_id", postgresql_where=text("added_by_id IS NOT NULL")),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(8), nullable=False)
    origin: Mapped[str] = mapped_column(String(20), nullable=False)
    added_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ProjectCounter(Base):
    """The last conversation number handed out per project and kind (kinds without a core row)."""

    __tablename__ = "project_counters"
    __table_args__ = (
        CheckConstraint(in_list("kind", KINDS), name="ck_project_counters_kind"),
        CheckConstraint("last_number >= 0", name="ck_project_counters_last_number"),
        {"schema": SCHEMA},
    )

    project_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))


class Thread(Base, TimestampMixin):
    """A topic, reply thread or mail thread of a conversation."""

    __tablename__ = "threads"
    __table_args__ = (
        UniqueConstraint("conversation_id", "external_thread_id", name="uq_threads_conversation_external"),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    external_thread_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: Always NULL for now: a source's titles are not taken (``schemas.ingest.ThreadIn``).
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    root_number: Mapped[int | None] = mapped_column(Integer, nullable=True)


class MessageKey(Base):
    """One external message id of a conversation; hash partitioned by ``conversation_id``."""

    __tablename__ = "message_keys"
    __table_args__ = (
        # Retention finds the keys of expired messages by the time in their ids.
        Index("ix_message_keys_conversation_passage", "conversation_id", "passage_id"),
        Index("ix_message_keys_marked", "conversation_id", postgresql_where=text("marked")),
        {"schema": SCHEMA, "postgresql_partition_by": "HASH (conversation_id)"},
    )

    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), primary_key=True
    )
    external_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    passage_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    state: Mapped[str] = mapped_column(String(8), nullable=False, default="live", server_default=text("'live'"))
    #: Known only from an export file so far: the first word of the source about the message counts more.
    imported: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    #: A person made the message, known only from a file, part of a request: it counts there although ``imported``.
    marked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
