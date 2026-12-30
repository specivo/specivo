"""Where chats come from: sources, the one-time codes that connect a chat, and who sent each batch.

``sources``
    One bot service as Specivo knows it. ``service_account_id`` is the only
    account that may send for it. ``kind`` is a label; nothing in Specivo
    depends on the platform. Specivo never holds the platform's token.
``connect_codes``
    What a person makes to connect a chat: only the SHA-256 of the code, the
    project, the access and client the chat gets (``access`` NULL: the
    source's default), who made it, when it expires, when it was used and for
    which conversation.
``ingest_batches``
    One row per accepted call, or per batch of an import: the conversation, the API key, the agent
    session, the person acted for or ``autonomous``, the mode, and how many
    events ended how; for a batch from an export file (``origin`` ``import``)
    also who imported it. A passage names the batch that stored it. Partitioned
    by month of ``received_at`` (:mod:`~specivo.conversations.services.partitions`).
    A record of the past, like an audit row: its core ids stay when the key
    or the person is deleted.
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
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import ACCESSES, SCHEMA, in_list
from specivo.models.base import Base, LockVersionMixin, TimestampMixin

SOURCE_KINDS: tuple[str, ...] = ("telegram", "slack", "whatsapp", "teams", "email", "generic")
SOURCE_ACTIVE = "active"
SOURCE_PAUSED = "paused"
SOURCE_STATUSES: tuple[str, ...] = (SOURCE_ACTIVE, SOURCE_PAUSED)

MODE_LIVE = "live"
MODE_BACKFILL = "backfill"
INGEST_MODES: tuple[str, ...] = (MODE_LIVE, MODE_BACKFILL)

ORIGIN_SOURCE = "source"
#: Somebody read the messages from an export file (``history_import``).
ORIGIN_IMPORT = "import"
BATCH_ORIGINS: tuple[str, ...] = (ORIGIN_SOURCE, ORIGIN_IMPORT)


class Source(Base, TimestampMixin, LockVersionMixin):
    """One bot service; see the module docstring."""

    __tablename__ = "sources"
    __table_args__ = (
        CheckConstraint(in_list("kind", SOURCE_KINDS), name="ck_sources_kind"),
        CheckConstraint(in_list("status", SOURCE_STATUSES), name="ck_sources_status"),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        Index(
            "ix_sources_service_account_id",
            "service_account_id",
            postgresql_where=text("service_account_id IS NOT NULL"),
        ),
        Index("ix_sources_created_by_id", "created_by_id", postgresql_where=text("created_by_id IS NOT NULL")),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(8), nullable=False, default=SOURCE_ACTIVE, server_default=text(f"'{SOURCE_ACTIVE}'")
    )
    # schemas.source.SourceSettings
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # NULL once the account was deleted: nobody can send for the source until it gets another.
    service_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ConnectCode(Base):
    """One code that connects one chat; see the module docstring."""

    __tablename__ = "connect_codes"
    __table_args__ = (
        UniqueConstraint("code_hash", name="uq_connect_codes_code_hash"),
        CheckConstraint(in_list("access", ACCESSES), name="ck_connect_codes_access"),
        Index("ix_connect_codes_project_id", "project_id"),
        Index("ix_connect_codes_created_by_id", "created_by_id", postgresql_where=text("created_by_id IS NOT NULL")),
        Index(
            "ix_connect_codes_conversation_id", "conversation_id", postgresql_where=text("conversation_id IS NOT NULL")
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    access: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # NULL once that person was deleted: the code is then void.
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conversation_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class IngestBatch(Base):
    """One accepted call of a source; see the module docstring."""

    __tablename__ = "ingest_batches"
    __table_args__ = (
        CheckConstraint(in_list("mode", INGEST_MODES), name="ck_ingest_batches_mode"),
        CheckConstraint(in_list("origin", BATCH_ORIGINS), name="ck_ingest_batches_origin"),
        Index("ix_ingest_batches_conversation_received", "conversation_id", "received_at"),
        # The few that are imports, for who brought a message.
        Index("ix_ingest_batches_imported", "id", postgresql_where=text("imported_by_id IS NOT NULL")),
        {"schema": SCHEMA, "postgresql_partition_by": "RANGE (received_at)"},
    )

    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True, server_default=func.now())
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    origin: Mapped[str] = mapped_column(
        String(8), nullable=False, default=ORIGIN_SOURCE, server_default=text(f"'{ORIGIN_SOURCE}'")
    )
    #: Who imported the file; a source sends as its own account.
    imported_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    agent_session_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    autonomous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    events: Mapped[int] = mapped_column(Integer, nullable=False)
    stored: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    stale: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    invalid: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    dropped: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
