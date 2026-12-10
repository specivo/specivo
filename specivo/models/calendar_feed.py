"""Calendar feeds: a secret URL a calendar application subscribes to, one way only.

A feed belongs to one person and is evaluated with that person's permissions
at every request (:mod:`specivo.services.ics_service`). Its URL carries a
random token; only the token's SHA-256 hash is stored (``token_hash``, as API
keys are), with its first characters (``token_prefix``) to tell feeds apart
in lists and logs. Revoking sets ``revoked_at``; the row stays so the audit
log keeps pointing at something.

Table ``calendar_feeds``
------------------------
``scope``
    ``me`` (the owner's items) or ``project`` (everything of ``project_id``
    the owner may see); ``project_id`` is set exactly when the scope is
    ``project`` (``ck_calendar_feeds_scope_project``). A deleted project or
    owner deletes the feed; ``ix_calendar_feeds_user_id`` covers every row
    (revoked ones too) so that cascade finds them by index.
``options``
    ``kinds`` (what the feed includes), ``issue_span`` (``due`` or
    ``span``) and ``alarms`` (always false for now).
``last_accessed_at``
    When a calendar application last read the feed, written at most once a
    minute.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base

SCOPE_ME = "me"
SCOPE_PROJECT = "project"
SCOPES: tuple[str, ...] = (SCOPE_ME, SCOPE_PROJECT)

NAME_MAX = 100
TOKEN_PREFIX_LENGTH = 8

SCOPE_CHECK_SQL = "scope IN ('me', 'project')"
SCOPE_PROJECT_CHECK_SQL = "(scope = 'project') = (project_id IS NOT NULL)"


class CalendarFeed(Base):
    """One subscribable feed of a person (see the module docstring)."""

    __tablename__ = "calendar_feeds"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_calendar_feeds_token_hash"),
        CheckConstraint(SCOPE_CHECK_SQL, name="ck_calendar_feeds_scope"),
        CheckConstraint(SCOPE_PROJECT_CHECK_SQL, name="ck_calendar_feeds_scope_project"),
        # Whole, not partial: deleting a user cascades to every feed, revoked ones included.
        Index("ix_calendar_feeds_user_id", "user_id"),
        Index("ix_calendar_feeds_project_id", "project_id", postgresql_where=text("project_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    scope: Mapped[str] = mapped_column(String(10), nullable=False)
    project_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(NAME_MAX), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    token_prefix: Mapped[str] = mapped_column(String(TOKEN_PREFIX_LENGTH), nullable=False)
    options: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def active(self) -> bool:
        """Whether the feed still answers (not revoked)."""
        return self.revoked_at is None

    def __repr__(self) -> str:
        return f"<CalendarFeed id={self.id} user_id={self.user_id} scope={self.scope!r} prefix={self.token_prefix!r}>"
