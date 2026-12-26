"""ExternalImageCopy — one image from another site that Specivo downloaded and serves itself."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin


class ExternalImageCopy(Base, TimestampMixin):
    """The copy of one external image URL, shared by every page that shows it.

    ``key`` is an HMAC of the URL (``specivo.services.external_image_copies``):
    it names the row, the stored file and the serving route, and only someone
    who read a page holding the URL learns it. ``status`` is ``pending`` until
    the worker has tried, then ``ok`` or a reason it is not shown
    (``too_large``, ``not_image``, ``blocked_address``, ``failed``,
    ``rate_limited``, ``over_quota``); ``next_attempt_at`` is when a retryable
    one may be tried again, or until when a dispatched try holds it.
    ``host`` is the URL's host and ``requester`` who first asked for it
    (``user:<id>``, or ``ip:<hash>`` for a visitor without an account): both
    only to cap how many URLs wait per host and per reader. ``last_seen_at`` is when a reader last asked for it,
    which the sweep uses to find copies no page may hold any more.
    """

    __tablename__ = "external_image_copies"
    __table_args__ = (
        UniqueConstraint("key", name="uq_external_image_copies_key"),
        Index("ix_external_image_copies_status_next", "status", "next_attempt_at"),
        Index("ix_external_image_copies_requester", "requester"),
        Index("ix_external_image_copies_host", "host"),
        Index("ix_external_image_copies_last_seen_at", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    requester: Mapped[str | None] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    byte_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<ExternalImageCopy id={self.id} status={self.status!r}>"
