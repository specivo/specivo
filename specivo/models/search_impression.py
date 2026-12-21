"""SearchImpression model: what one search returned, under its search id.

One row per signed-in search over the web page, the search API and the MCP
search tool (``specivo.services.search_impressions``). The query text is not
here: it stays in the ``search_query`` audit row whose ``event_id`` is this
row's ``id``, so one place holds the sensitive text and its retention.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base

#: Who made the search: a person, or an account that works for one (an agent) or a service account.
ACTOR_PERSON = "person"
ACTOR_AGENT = "agent"
#: Where the search came from.
CHANNEL_WEB = "web"
CHANNEL_API = "api"
CHANNEL_MCP = "mcp"


class SearchImpression(Base):
    """The page of results one search returned: refs, ranks, scores, and the set-up that ranked them.

    ``results`` is a list of ``{"ref", "rank", "score", "source"}`` with
    ``ref`` like ``issue:12`` (ids, never titles or slugs) and ``source``
    ``keyword``, ``semantic`` or ``both``. ``opened`` holds the ranks the
    searcher opened from the web page. Deleting the user deletes their
    rows (``ON DELETE CASCADE``: they are that person's searches); the
    daily purge removes rows past ``SEARCH_IMPRESSION_RETENTION_DAYS``.
    The query text is in the search's audit row and follows the audit
    log's own retention.
    """

    __tablename__ = "search_impressions"
    __table_args__ = (
        # The purge (oldest first) and the replay's period.
        Index("ix_search_impressions_occurred_at", "occurred_at"),
        # The user's rows: the ``ON DELETE SET NULL`` of a deleted user, and the open check.
        Index("ix_search_impressions_user_id", "user_id"),
        CheckConstraint("actor_kind IN ('person', 'agent')", name="ck_search_impressions_actor_kind"),
        CheckConstraint("channel IN ('web', 'api', 'mcp')", name="ck_search_impressions_channel"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    # Not foreign keys, as on the audit row: the impression outlives a rebuilt session, a dropped model
    # and a deleted project, and holds only their ids.
    agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    channel: Mapped[str] = mapped_column(String(8), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    # The names of the filters in use, never their values.
    filters: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), nullable=False, default=list, server_default=text("'{}'")
    )
    page_offset: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The search's total matches; null when the project gate left results of the page out, so the row
    # never counts items of projects that do not allow impressions.
    total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ranking_hash: Mapped[str] = mapped_column(String(16), nullable=False)
    results: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    opened: Mapped[list[int]] = mapped_column(
        ARRAY(SmallInteger), nullable=False, default=list, server_default=text("'{}'")
    )
