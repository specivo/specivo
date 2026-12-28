"""Erasing a person's data on request: what was asked, how far each conversation is, and who is not recorded again.

``erasure_requests``
    One row per request of an administrator. ``subject`` names the accounts
    (``identities.id``) and the external participants by id, never by name.
    ``preview`` waits for the confirmation, ``running`` is worked on by the
    job, ``done`` and ``failed`` are its ends; ``error`` is a code or the
    class of an error, never a message. ``keep_block``: nothing the accounts
    send is stored afterwards either.
``erasure_conversations``
    The conversations of a confirmed request. ``counts`` is what was erased so
    far, ``items`` the issues and decisions with copied words (``issue:12``)
    and what became of them, ``merged_numbers`` other people's passages that
    hold words of the person since a merge. The job needs no position: what
    still has words is what is left. While a row ``withholds``, no transcript is
    imported into its conversation: the file would bring the words back.
``erasure_blocks``
    Accounts whose events are not stored, by a keyed hash of the source and
    the account's id: one row for each request that needs the account blocked,
    so two requests about one person do not lift each other's. A row goes with
    the end of its request unless it is ``kept``: the request asked for that,
    or the person asked not to be recorded.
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
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
from specivo.models.base import Base

PREVIEW = "preview"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
ERASURE_STATUSES: tuple[str, ...] = (PREVIEW, RUNNING, DONE, FAILED)


class ErasureRequest(Base):
    """One request to erase a person; see the module docstring."""

    __tablename__ = "erasure_requests"
    __table_args__ = (
        CheckConstraint(in_list("status", ERASURE_STATUSES), name="ck_erasure_requests_status"),
        Index("ix_erasure_requests_running", "id", postgresql_where=text("status = 'running'")),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        *(
            Index(f"ix_erasure_requests_{name}", name, postgresql_where=text(f"{name} IS NOT NULL"))
            for name in ("requested_by_id", "confirmed_by_id")
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    #: ``{"accounts": [identity ids], "external_participants": [ids]}``
    subject: Mapped[dict[str, list[int]]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default=PREVIEW, server_default=text("'preview'"))
    keep_block: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    counts: Mapped[dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: Failed tries in a row; the job gives up after a few.
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    requested_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confirmed_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ErasureConversation(Base):
    """One conversation of a confirmed request; see the module docstring."""

    __tablename__ = "erasure_conversations"
    __table_args__ = (Index("ix_erasure_conversations_conversation_id", "conversation_id"), {"schema": SCHEMA})

    request_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.erasure_requests.id", ondelete="CASCADE"), primary_key=True
    )
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), primary_key=True
    )
    counts: Mapped[dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    items: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    merged_numbers: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=text("'{}'::integer[]")
    )
    #: Passages that were the person's until somebody gave them to another speaker.
    given_away: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=text("'{}'::integer[]")
    )
    #: No transcript is imported and the recording is not for everybody; false where nothing was said or recorded.
    withholds: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ErasureBlock(Base):
    """One account that is not recorded; see the module docstring."""

    __tablename__ = "erasure_blocks"
    __table_args__ = (
        Index("ix_erasure_blocks_request_id", "request_id"),
        {"schema": SCHEMA},
    )

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[int] = mapped_column(BigInteger, ForeignKey(f"{SCHEMA}.erasure_requests.id"), primary_key=True)
    kept: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
