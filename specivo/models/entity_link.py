"""EntityLink model: a link written in an issue description, a comment or a wiki page."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

# Source types: the text a link is written in.
SOURCE_ISSUE = "issue"
SOURCE_JOURNAL = "journal"
SOURCE_WIKI_PAGE = "wiki_page"
SOURCE_TYPES = (SOURCE_ISSUE, SOURCE_JOURNAL, SOURCE_WIKI_PAGE)

# Target types: what a link points at.
TARGET_ISSUE = "issue"
TARGET_WIKI_PAGE = "wiki_page"
TARGET_ATTACHMENT = "attachment"

# Kinds of text link.
KIND_WIKI_LINK = "wiki_link"  # [[Page]] / [[Page|label]]
KIND_MENTION = "mention"  # KEY-123, or a link to a page of this instance
KIND_ATTACHMENT_LINK = "attachment_link"  # a bare attachment filename as a link or image target
TEXT_KINDS = (KIND_WIKI_LINK, KIND_MENTION, KIND_ATTACHMENT_LINK)

# A link someone made on purpose, by accepting a suggested link between an issue
# and a wiki page or between two pages (two issues get an ``IssueRelation``).
# It is not parsed from text, so rebuilding a source leaves it alone.
KIND_TYPED_LINK = "typed_link"
# What a typed link says about its target, read from the source: "this page documents ...".
TYPED_LINK_TYPES = ("documents", "implements", "decided_in", "supersedes", "see_also")


class EntityLink(Base, ProvenanceMixin):
    """One link from a source text to an issue, wiki page or attachment.

    Text links are derived data: ``EntityLinkService.rebuild_source`` replaces
    the text-link rows of one source from its committed text, so they are never edited
    in place except to resolve a target that did not exist yet.

    Typed foreign keys
    ------------------
    Like ``journals``, the source and the target are separate typed FK columns
    rather than a polymorphic ``(type, id)`` pair, so deleting a source removes
    its links in the database (CASCADE) and deleting a target turns its links
    into unresolved ones (SET NULL). ``target_ref`` keeps the target as written
    (a slug, ``KEY-N`` or a filename), so an unresolved link resolves when the
    target is created or renamed to match.

    Provenance (``ProvenanceMixin``): text links have origin ``text``; a
    typed link the origin of whoever made it (``similarity`` when it came from
    an accepted suggestion). A rebuild keeps the rows of links still in the
    text and their ``created_at``. A new text link is dated when it was
    written by a live edit, and by its source (the issue's or comment's
    creation, the page's first version) when a full rebuild (also after a
    restored database dump) or an import writes it. A page restored from the
    trash is a live edit: it held no links while in the trash, so its links
    are dated at the restore.

    Structured connections (relations, parent/child, attachments, commits and
    pull requests) live in their own tables and are merged at read time.

    One kind is not derived: ``typed_link`` rows are written when someone
    accepts a suggested link (``link_suggestion_service``) and are never
    touched by a rebuild. They come from an issue or a wiki page, never from a
    comment, and carry a ``link_type``.
    """

    __tablename__ = "entity_links"

    __table_args__ = (
        CheckConstraint(
            "(source_issue_id IS NOT NULL)::int + (source_journal_id IS NOT NULL)::int"
            " + (source_wiki_page_id IS NOT NULL)::int = 1",
            name="ck_entity_links_one_source",
        ),
        CheckConstraint(
            "(target_issue_id IS NOT NULL)::int + (target_wiki_page_id IS NOT NULL)::int"
            " + (target_attachment_id IS NOT NULL)::int <= 1",
            name="ck_entity_links_one_target",
        ),
        CheckConstraint(
            "(kind = 'typed_link') = (link_type IS NOT NULL)"
            " AND (link_type IS NULL OR link_type IN"
            " ('documents', 'implements', 'decided_in', 'supersedes', 'see_also'))",
            name="ck_entity_links_link_type",
        ),
        Index(
            "uq_entity_links_source_target",
            "source_issue_id",
            "source_journal_id",
            "source_wiki_page_id",
            "kind",
            "target_type",
            "target_project_id",
            "target_ref",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_entity_links_source_journal_id", "source_journal_id"),
        Index("ix_entity_links_source_wiki_page_id", "source_wiki_page_id"),
        Index("ix_entity_links_source_project_id", "source_project_id"),
        # Target, then id: a capped read of the links into one item takes them in order (``entity_link_neighbours``).
        Index("ix_entity_links_target_issue_id_id", "target_issue_id", "id"),
        Index("ix_entity_links_target_wiki_page_id_id", "target_wiki_page_id", "id"),
        # Partial: few links point at a file. Deleting an attachment clears its links (SET NULL).
        Index(
            "ix_entity_links_target_attachment_id",
            "target_attachment_id",
            postgresql_where=text("target_attachment_id IS NOT NULL"),
        ),
        Index("ix_entity_links_target_project_id", "target_project_id"),
        Index(
            "ix_entity_links_prefix_project_id",
            "prefix_project_id",
            postgresql_where=text("prefix_project_id IS NOT NULL"),
        ),
        Index(
            "ix_entity_links_unresolved",
            "target_type",
            "target_project_id",
            "target_ref",
            postgresql_where=text(
                "target_issue_id IS NULL AND target_wiki_page_id IS NULL AND target_attachment_id IS NULL"
            ),
        ),
        # No index on the person columns of the provenance (migration 0154): users are never
        # deleted and no read starts from them. The API key and agent session ones stay: keys
        # are deleted and merged sessions too, both SET NULL.
        *provenance_table_args("entity_links", user_indexes=False),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    source_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    source_journal_id: Mapped[int | None] = mapped_column(ForeignKey("journals.id", ondelete="CASCADE"), nullable=True)
    source_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
    )
    source_project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    target_wiki_page_id: Mapped[int | None] = mapped_column(
        ForeignKey("wiki_pages.id", ondelete="SET NULL"), nullable=True
    )
    target_attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
    )
    target_project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    target_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    display_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The own-wiki reading of ``[[KEY:rest]]`` when ``KEY`` names this project: shown only to a
    # reader who may not read that project's wiki, who sees the link as a title of the own wiki
    # (see ``wiki_link_rows``). NULL for every other row; the key's project going away (SET NULL)
    # leaves the row a plain own-wiki title, as the key now names no project.
    prefix_project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    # Only for ``typed_link``: one of ``TYPED_LINK_TYPES``.
    link_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    # When the row was written; differs from ``created_at`` for a source-dated link (restored by a downgrade).
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def is_resolved(self) -> bool:
        return (
            self.target_issue_id is not None
            or self.target_wiki_page_id is not None
            or self.target_attachment_id is not None
        )

    def __repr__(self) -> str:
        return (
            f"<EntityLink id={self.id} {self.source_type} -> {self.target_type} "
            f"{self.kind} ref={self.target_ref!r} resolved={self.is_resolved}>"
        )
