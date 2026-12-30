"""Who the accounts of a chat source are: what is known of each account, whose it is, and what was mapped before.

``identities``
    One row per account of a source, keyed by the id the source gives it,
    which never changes. ``display_name`` and ``username`` are what the source
    last said: shown, never trusted. ``user_id`` with ``verified_at`` is the
    **verified link**: that user proved the account is theirs with a code
    (or an administrator said so). ``verified_at`` stays when the link goes:
    the account was somebody's once. ``period_started_at`` is when the link
    last changed after the first one. ``do_not_record``: what the account sends
    is not stored (``services.erasure_blocks``). ``id`` names the row in the API.
``identity_memory``
    Per project: the external participant an account was mapped to by hand, for
    the next chat of the project it writes in. Never a user: only a verified
    link says that an account is a user's.
``link_codes``
    The one code a user has open to link an account: only its SHA-256. A new
    code replaces the row and a used one deletes it.
``member_removals``
    Users somebody took out of a conversation's members by hand. A verified
    link does not bring them back; adding them by hand does.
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
    String,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA
from specivo.core.constants import TRANSCRIPT_MAX_SPEAKER_CHARS
from specivo.models.base import Base

_EXTERNAL_USER_ID_MAX = 200


class ChatIdentity(Base):
    """One account of a source; see the module docstring."""

    __tablename__ = "identities"
    __table_args__ = (
        UniqueConstraint("id", name="uq_identities_id"),
        CheckConstraint("user_id IS NULL OR verified_at IS NOT NULL", name="ck_identities_verified"),
        Index("ix_identities_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
        {"schema": SCHEMA},
    )

    source_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.sources.id", ondelete="CASCADE"), primary_key=True
    )
    external_user_id: Mapped[str] = mapped_column(String(_EXTERNAL_USER_ID_MAX), primary_key=True)
    id: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(TRANSCRIPT_MAX_SPEAKER_CHARS), nullable=True)
    username: Mapped[str | None] = mapped_column(String(TRANSCRIPT_MAX_SPEAKER_CHARS), nullable=True)
    # A soft reference (no foreign key): NULL again once the link was removed or the user deleted.
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When the link last changed after the first one: what was written before is not the present user's.
    period_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    do_not_record: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    #: When the person was last recorded again. An export file must not bring what was written before.
    recorded_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IdentityMemory(Base):
    """Who an account was in a project; see the module docstring."""

    __tablename__ = "identity_memory"
    __table_args__ = (
        Index("ix_identity_memory_source_id", "source_id"),
        Index("ix_identity_memory_external_participant_id", "external_participant_id"),
        {"schema": SCHEMA},
    )

    project_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    source_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.sources.id", ondelete="CASCADE"), primary_key=True
    )
    external_user_id: Mapped[str] = mapped_column(String(_EXTERNAL_USER_ID_MAX), primary_key=True)
    external_participant_id: Mapped[int] = mapped_column(Integer, nullable=False)


class LinkCode(Base):
    """The code a user has open; see the module docstring."""

    __tablename__ = "link_codes"
    __table_args__ = (UniqueConstraint("code_hash", name="uq_link_codes_code_hash"), {"schema": SCHEMA})

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MemberRemoval(Base):
    """Somebody taken out of a conversation by hand; see the module docstring."""

    __tablename__ = "member_removals"
    __table_args__ = (Index("ix_member_removals_user_id", "user_id"), {"schema": SCHEMA})

    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
