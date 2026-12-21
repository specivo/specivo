"""Wiki models — per-project wiki, pages, content versioning, and redirects."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from specivo.models.base import Base, LockVersionMixin, TimestampMixin
from specivo.models.user import User


class Wiki(Base, TimestampMixin):
    """Per-project wiki container. One wiki per project."""

    __tablename__ = "wikis"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True)
    # status: 1=active, 0=closed
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    def __repr__(self) -> str:
        return f"<Wiki id={self.id} project_id={self.project_id}>"


class WikiPage(Base, TimestampMixin, LockVersionMixin):
    """A single wiki page with a URL-friendly slug."""

    __tablename__ = "wiki_pages"

    __table_args__ = (
        Index(
            "uq_wiki_pages_wiki_slug_active",
            "wiki_id",
            "slug",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Deleting a user clears it; only pages in the trash have one.
        Index("ix_wiki_pages_deleted_by_id", "deleted_by_id", postgresql_where=text("deleted_by_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    protected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Indexed for the trash purge, which looks for old deleted pages across all wikis.
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None, index=True
    )
    deleted_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Relationships
    wiki: Mapped[Wiki] = relationship("Wiki", lazy="raise")
    contents: Mapped[list[WikiContent]] = relationship(
        "WikiContent",
        back_populates="page",
        lazy="raise",
        order_by="WikiContent.version.desc()",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self) -> str:
        return f"<WikiPage id={self.id} slug={self.slug!r} wiki_id={self.wiki_id}>"


class WikiContent(Base, TimestampMixin):
    """One version of a wiki page's content. Every edit creates a new row."""

    __tablename__ = "wiki_contents"

    __table_args__ = (
        UniqueConstraint("page_id", "version", name="uq_wiki_contents_page_version"),
        Index("uq_wiki_contents_current_page", "page_id", unique=True, postgresql_where=text("is_current")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Led by uq_wiki_contents_page_version (page_id, version).
    page_id: Mapped[int] = mapped_column(ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=False)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    comments: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # The agent session (connection window, ``agent_sessions.id``) the row was written in, stamped on
    # insert from the acting principal (``acted_for_stamps``); the evidence trail starts here. A plain
    # integer like ``security_audit_logs.agent_session_id``: the audit rows outlive the session row.
    agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The person an agent wrote the version for, stamped on insert (``acted_for_stamps``) like
    # ``journals.on_behalf_of_id``; who may open the version's evidence trail. No index: users are
    # never deleted and no read starts from it.
    on_behalf_of_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # True on the page's highest version only. Kept by the database (trg_wiki_contents_current
    # and trg_wiki_contents_current_moved, migration 0142) for every path that writes a
    # version; keyword search reads only current versions. Never set it from Python. A new
    # version is marked after its insert, so the value an object holds right after its flush
    # is stale: read the column from the database.
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    page: Mapped[WikiPage] = relationship("WikiPage", back_populates="contents", lazy="raise")
    author: Mapped[User] = relationship("User", foreign_keys=[author_id], lazy="raise")

    def __repr__(self) -> str:
        return f"<WikiContent id={self.id} page_id={self.page_id} version={self.version}>"


class WikiRedirect(Base):
    """Redirect from old slug to new slug after page rename."""

    __tablename__ = "wiki_redirects"

    __table_args__ = (UniqueConstraint("wiki_id", "title_from", name="uq_wiki_redirects_from"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Led by uq_wiki_redirects_from (wiki_id, title_from).
    wiki_id: Mapped[int] = mapped_column(ForeignKey("wikis.id", ondelete="CASCADE"), nullable=False)
    title_from: Mapped[str] = mapped_column(String(255), nullable=False)
    redirected_to: Mapped[str] = mapped_column(String(255), nullable=False)

    def __repr__(self) -> str:
        return f"<WikiRedirect id={self.id} from={self.title_from!r} to={self.redirected_to!r}>"
