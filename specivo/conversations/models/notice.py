"""The texts that tell a chat it is recorded.

``notice_texts`` keeps every version per language; one per language is
active. A version never changes: another text is another version, so a chat's
``notice_language`` and ``notice_version`` say which text was posted there.
``text`` holds the placeholders (:mod:`~specivo.conversations.services.notice_texts`),
``filled_text`` the words that were posted; NULL while a setting it needs was
empty, and then nobody can have posted it.
Without an author: a default text of the product.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA
from specivo.models.base import Base


class NoticeText(Base):
    """One version of the notice in one language; see the module docstring."""

    __tablename__ = "notice_texts"
    __table_args__ = (
        UniqueConstraint("language", "version", name="uq_notice_texts_language_version"),
        CheckConstraint("version > 0", name="ck_notice_texts_version"),
        Index("uq_notice_texts_active", "language", unique=True, postgresql_where=text("active")),
        # Soft reference (no foreign key): a core delete clears it by this (soft_references).
        Index("ix_notice_texts_created_by_id", "created_by_id", postgresql_where=text("created_by_id IS NOT NULL")),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    filled_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
