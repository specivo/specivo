"""Quotes copied into issues: what an issue created from passages holds of the meeting's words.

``passage_quote_copies``
    One row per issue created from an excerpt with "Copy the quote". The
    issue holds the words as they were then, in its description and its
    history; a later redaction does not reach them, so it lists the issues
    holding a copy (``specivo.services.quote_copies``).

    The record lives apart from the ``created_from`` link on purpose: the
    words stay in the issue when the link is removed, so the record must
    stay too. It goes only with the issue (``issue_id``, ``ON DELETE
    CASCADE``) or with the conversation's transcript (``conversation_id`` is a
    soft reference into schema ``conv``, deleted explicitly with it,
    ``meeting_conversation``). ``link_id`` names the link it was made with
    while that link exists (``ON DELETE SET NULL``).

    ``quote_copy``: ``copied`` (recorded when the issue was created, with
    ``copied_numbers``, the passage numbers the words came from, and
    ``copied_parts``, the excerpt's parts then: ``from``, ``to``,
    ``span_start``, ``span_end``) or ``unknown``: the issue may hold words of
    any passage of the conversation (made without the quote, whose subject and
    description are the caller's; made before copies were recorded; or an
    import or a passage delete since, so the numbers no longer name the words).
    An ``unknown`` copy matches every redaction of its conversation; its
    numbers are informational only.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base

#: The words were copied into the issue (recorded when it was created).
QUOTE_COPIED = "copied"
#: The issue may hold words of any passage of the conversation.
QUOTE_COPY_UNKNOWN = "unknown"
QUOTE_COPY_STATES: tuple[str, ...] = (QUOTE_COPIED, QUOTE_COPY_UNKNOWN)
#: Check constraint SQL, shared by the model and the migration.
QUOTE_COPY_CHECK_SQL = "quote_copy IN (" + ", ".join(f"'{s}'" for s in QUOTE_COPY_STATES) + ")"


class PassageQuoteCopy(Base):
    """One quote copied into an issue; see the module docstring."""

    __tablename__ = "passage_quote_copies"
    __table_args__ = (
        CheckConstraint(QUOTE_COPY_CHECK_SQL, name="ck_passage_quote_copies_quote_copy"),
        Index("ix_passage_quote_copies_conversation_id", "conversation_id"),
        Index("ix_passage_quote_copies_issue_id", "issue_id"),
        Index("ix_passage_quote_copies_link_id", "link_id", postgresql_where=text("link_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=False)
    link_id: Mapped[int | None] = mapped_column(ForeignKey("passage_links.id", ondelete="SET NULL"), nullable=True)
    quote_copy: Mapped[str] = mapped_column(String(8), nullable=False)
    copied_numbers: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)
    copied_parts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
