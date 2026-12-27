"""What hangs on a chat message besides its text, in schema ``conv``: attachments and reactions.

``passage_attachments``
    One row per attachment, ``position`` 1..n as sent. Specivo keeps no file:
    only the kind, the name, the type, the size, the duration, the file's id
    at the source, and the ``text`` taken from it (a voice transcript, a
    caption), which is searched with the message's own. A redaction of the
    message puts the placeholder in place of ``filename`` and ``text`` and
    keeps what they were (its ``attachments``).
``passage_reactions``
    One row per message, speaker and emoji. ``changed_at`` is the time of the
    last event about it; a reaction taken back stays with ``active`` false, so
    an older event that arrives late cannot bring it back.

Both are partitioned like ``passages``, by kind and then by month of
``passage_id``, so a message and what hangs on it sit in sibling partitions,
and both go with their passage (``ON DELETE CASCADE``).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
from specivo.conversations.models.passage import LIST_BY_KIND
from specivo.models.base import Base

ATTACHMENT_KINDS: tuple[str, ...] = ("voice", "audio", "video", "photo", "document", "sticker", "other")
FILENAME_MAX = 255
EMOJI_MAX = 64


def _passage_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["kind", "passage_id"],
        [f"{SCHEMA}.passages.kind", f"{SCHEMA}.passages.id"],
        ondelete="CASCADE",
        name=f"fk_{table}_passage",
    )


class PassageAttachment(Base):
    """One attachment of a message; see the module docstring."""

    __tablename__ = "passage_attachments"
    __table_args__ = (
        _passage_fk("passage_attachments"),
        CheckConstraint(in_list("attachment_kind", ATTACHMENT_KINDS), name="ck_passage_attachments_kind"),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    passage_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    # Removed with its passage (cascade), so no foreign key of its own to the conversation.
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    attachment_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    filename: Mapped[str | None] = mapped_column(String(FILENAME_MAX), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    external_file_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)


class PassageReaction(Base):
    """One speaker's emoji on a message; see the module docstring."""

    __tablename__ = "passage_reactions"
    __table_args__ = (
        _passage_fk("passage_reactions"),
        Index("ix_passage_reactions_speaker_id", "speaker_id"),
        {"schema": SCHEMA, "postgresql_partition_by": LIST_BY_KIND},
    )

    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    passage_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    speaker_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(f"{SCHEMA}.speakers.id", ondelete="CASCADE", name="fk_passage_reactions_speaker"),
        primary_key=True,
    )
    emoji: Mapped[str] = mapped_column(String(EMOJI_MAX), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
