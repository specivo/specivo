"""Wiki service — page CRUD, content versioning, redirects."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload
from sqlalchemy.orm.exc import StaleDataError

from specivo.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.sql_ids import id_in
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage, WikiRedirect
from specivo.schemas.search import SearchSourceType
from specivo.services import agent_write_guard
from specivo.services.entity_link_index import queue_entity_links
from specivo.services.markdown_budget import check_markdown_length
from specivo.services.permission_service import Permission
from specivo.services.search_index_service import sync_sources
from specivo.services.webhook_events import emit_wiki_page_updated
from specivo.services.wiki_utils import slugify as _slugify

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WikiTrashPurge:
    """What a trash purge deleted: the page ids, and the attachment files to remove after commit."""

    page_ids: list[int]
    files: list[Path]


class WikiPageSummary(NamedTuple):
    """The columns of a wiki page that page lists and trees show: no ORM object, no content.

    A wiki can hold tens of thousands of pages and every page view draws its
    tree, so the list is read as plain rows (``WikiService.list_pages``).
    """

    id: int
    title: str
    slug: str
    parent_id: int | None
    protected: bool
    lock_version: int
    created_at: datetime
    updated_at: datetime


_SUMMARY_COLUMNS = (
    WikiPage.id,
    WikiPage.title,
    WikiPage.slug,
    WikiPage.parent_id,
    WikiPage.protected,
    WikiPage.lock_version,
    WikiPage.created_at,
    WikiPage.updated_at,
)


#: The unique indexes two versions written to one page at the same time can collide on.
_VERSION_COLLISION_INDEXES = ("uq_wiki_contents_page_version", "uq_wiki_contents_current_page")


def is_version_collision(exc: IntegrityError) -> bool:
    """Whether *exc* is a new wiki version colliding with one written concurrently to the same page."""
    message = str(exc.orig) if exc.orig else ""
    return any(f'"{name}"' in message for name in _VERSION_COLLISION_INDEXES)


class WikiService:
    """Service layer for wiki operations."""

    async def require_module_enabled(self, session: AsyncSession, project_id: int) -> None:
        """Raise ``PermissionDeniedError`` unless the wiki module is enabled for *project_id*.

        Once an admin turns the wiki off, nothing may read or change its
        pages (the REST routes check this too).
        """
        from specivo.services.permission_service import is_module_enabled

        if not await is_module_enabled(session, project_id, "wiki"):
            raise PermissionDeniedError("Wiki module is not enabled for this project")

    async def get_wiki(self, session: AsyncSession, project_id: int) -> Wiki | None:
        """Get existing wiki for the project, or return None."""
        return await self._get_wiki(session, project_id)

    async def get_or_create_wiki(self, session: AsyncSession, project_id: int) -> Wiki:
        """Get existing wiki for the project, or create one."""
        stmt = select(Wiki).where(Wiki.project_id == project_id)
        result = await session.execute(stmt)
        wiki = result.scalar_one_or_none()
        if wiki is not None:
            return wiki

        try:
            wiki = Wiki(project_id=project_id)
            session.add(wiki)
            await session.flush()
            return wiki
        except IntegrityError:
            await session.rollback()
            result = await session.execute(stmt)
            wiki = result.scalar_one_or_none()
            if wiki is not None:
                return wiki
            raise

    async def create_page(
        self,
        session: AsyncSession,
        project_id: int,
        title: str,
        text: str,
        author: User,
        parent_slug: str | None = None,
        comments: str | None = None,
        *,
        limit_text_length: bool = True,
        emit_webhook: bool = True,
    ) -> tuple[WikiPage, WikiContent]:
        """Create a wiki page with initial content (version 1).

        The link graph follows by itself (``entity_link_index``).
        ``limit_text_length=False`` lets it keep a page longer than
        ``MAX_MARKDOWN_CHARS``; it is then shown as plain text.
        ``emit_webhook=False`` sends no ``wiki.page.updated`` event (a page the
        system creates on its own, such as the Home page).
        """
        if limit_text_length:
            check_markdown_length(text, "text")
        await agent_write_guard.wiki_page_create(session, author, project_id, None)
        wiki = await self.get_or_create_wiki(session, project_id)
        slug = _slugify(title)

        parent_id: int | None = None
        if parent_slug:
            parent_page = await self._get_page_by_slug(session, wiki.id, parent_slug)
            if parent_page is None:
                raise NotFoundError(f"Parent page '{parent_slug}' not found")
            parent_id = parent_page.id
            await agent_write_guard.wiki_page_create(session, author, project_id, parent_id)

        # Titles with no Latin/digit characters (e.g. Thai-only) slugify to
        # an empty string, which is neither addressable nor unique. Insert with a
        # throwaway unique placeholder so the row flushes without colliding, then
        # swap in a stable, unique, id-based slug once the id is assigned.
        page = WikiPage(
            wiki_id=wiki.id,
            title=title,
            slug=slug or f"tmp-{uuid.uuid4().hex}",
            parent_id=parent_id,
        )
        session.add(page)

        try:
            await session.flush()
        except IntegrityError as exc:
            msg = str(exc.orig).lower() if exc.orig else ""
            if "uq_wiki_pages_wiki_slug" in msg or "uq_wiki_pages_wiki_slug_active" in msg:
                raise AppError(
                    code="conflict",
                    message=f"A page with slug '{slug}' already exists",
                    status_code=409,
                ) from exc
            raise

        if not slug:
            slug = page.slug = f"page-{page.id}"
            await session.flush()
            # The UPDATE expires server-side columns (e.g. updated_at); reload so
            # the caller can serialize the page without triggering lazy IO.
            await session.refresh(page)

        content = WikiContent(
            page_id=page.id,
            author_id=author.id,
            text=text,
            version=1,
            comments=comments,
        )
        session.add(content)
        await session.flush()

        if emit_webhook:
            await emit_wiki_page_updated(session, project_id, page, content, author, created=True)
        return page, content

    async def get_page(
        self,
        session: AsyncSession,
        project_id: int,
        slug: str,
    ) -> tuple[WikiPage, WikiContent]:
        """Get a page by slug, following redirects. Returns page + latest content.

        The slug is normalized (lowercased, underscores → hyphens) so callers
        can pass titles like ``GDB_Illusion_of_Choice`` and still find the page.
        """
        slug = _slugify(slug)
        wiki = await self._get_wiki(session, project_id)
        if wiki is None:
            raise NotFoundError(f"Wiki page '{slug}' not found")

        page = await self._get_page_by_slug(session, wiki.id, slug)

        # Follow redirect if page not found directly
        if page is None:
            redirect = await self._get_redirect(session, wiki.id, slug)
            if redirect is not None:
                page = await self._get_page_by_slug(session, wiki.id, redirect.redirected_to)

        if page is None:
            raise NotFoundError(f"Wiki page '{slug}' not found")

        content = await self._get_latest_content(session, page.id)
        if content is None:
            raise NotFoundError(f"Wiki page '{slug}' has no content")

        return page, content

    async def update_page(
        self,
        session: AsyncSession,
        page_id: int,
        text: str,
        author: User,
        lock_version: int,
        comment: str | None = None,
    ) -> tuple[WikiPage, WikiContent]:
        """Update page content, creating a new version."""
        check_markdown_length(text, "text")
        page = await self._get_page_by_id(session, page_id)
        if page is None:
            raise NotFoundError("Wiki page not found")
        await agent_write_guard.wiki_page_write(session, author, Permission.MANAGE_WIKI, page)

        if page.lock_version != lock_version:
            raise ConflictError("Page has been modified by another user. Please refresh and try again.")

        # Get current max version
        stmt = select(func.max(WikiContent.version)).where(WikiContent.page_id == page.id)
        result = await session.execute(stmt)
        max_version = result.scalar_one_or_none() or 0

        content = WikiContent(
            page_id=page.id,
            author_id=author.id,
            text=text,
            version=max_version + 1,
            comments=comment,
        )
        session.add(content)

        # A new version changes the page: write its row, which moves updated_at (the ref check's
        # "changed") and bumps lock_version through version_id_col. Assigning an attribute its
        # own value would not: SQLAlchemy writes no UPDATE for a row without a net change.
        page.updated_at = func.now()
        try:
            await session.flush()
        except StaleDataError:
            # Another save changed the page between the check above and this write.
            raise ConflictError("Page has been modified by another user. Please refresh and try again.") from None
        except IntegrityError as exc:
            # A version written at the same moment by something that does not bump
            # lock_version (an import adding revisions) took this number or the
            # current mark first.
            if not is_version_collision(exc):
                raise
            raise ConflictError("Page has been modified by another user. Please refresh and try again.") from None
        await session.refresh(page)

        wiki = await self._get_wiki_by_id(session, page.wiki_id)
        if wiki is not None:
            await emit_wiki_page_updated(session, wiki.project_id, page, content, author, created=False)
        return page, content

    async def ensure_home_page(self, session: AsyncSession, project_id: int, author: User) -> WikiPage:
        """Ensure the Home page exists for the project's wiki.

        Auto-creates it if missing. Returns the Home page.
        """
        wiki = await self.get_or_create_wiki(session, project_id)
        home = await self._get_page_by_slug(session, wiki.id, "home")
        if home is not None:
            return home

        page, _content = await self.create_page(
            session,
            project_id,
            "Home",
            "Welcome to the wiki. Edit this page to get started.",
            author,
            comments="Auto-created home page",
            emit_webhook=False,
        )
        return page

    async def delete_page(
        self,
        session: AsyncSession,
        page_id: int,
        deleted_by: User,
        *,
        cascade_children: bool = False,
    ) -> list[int]:
        """Soft-delete a wiki page.

        The Home page (slug='home') cannot be deleted.
        If cascade_children is True, all descendants are also soft-deleted.
        If False, children are re-parented to the deleted page's parent.

        Returns list of soft-deleted page IDs.
        """
        page = await self._get_page_by_id(session, page_id)
        if page is None:
            raise NotFoundError("Wiki page not found")
        if page.slug == "home":
            raise ValidationError("The Home page cannot be deleted")
        await agent_write_guard.wiki_page_write(session, deleted_by, Permission.DELETE_WIKI_PAGES, page)

        now = datetime.now(UTC)
        deleted_ids: list[int] = [page.id]

        page.deleted_at = now
        page.deleted_by_id = deleted_by.id

        if cascade_children:
            # Recursively find all descendants
            ids_to_check = {page.id}
            all_descendant_ids: set[int] = set()
            while ids_to_check:
                stmt = select(WikiPage.id).where(
                    id_in(WikiPage.parent_id, ids_to_check),
                    WikiPage.deleted_at.is_(None),
                )
                result = await session.execute(stmt)
                child_ids = {row[0] for row in result.all()}
                new_ids = child_ids - all_descendant_ids
                all_descendant_ids.update(new_ids)
                ids_to_check = new_ids

            if all_descendant_ids:
                await session.execute(
                    update(WikiPage)
                    .where(id_in(WikiPage.id, all_descendant_ids))
                    .values(deleted_at=now, deleted_by_id=deleted_by.id)
                )
                deleted_ids.extend(all_descendant_ids)
        else:
            # Re-parent children to the deleted page's parent
            await session.execute(
                update(WikiPage)
                .where(WikiPage.parent_id == page.id, WikiPage.deleted_at.is_(None))
                .values(parent_id=page.parent_id)
            )

        await session.flush()

        # Descendants were soft-deleted by a bulk UPDATE the session events
        # cannot see, so drop their search chunks and stored links explicitly.
        await sync_sources(session, [(SearchSourceType.WIKI_PAGE, pid) for pid in deleted_ids])
        queue_entity_links(session, [("wiki_page", pid) for pid in deleted_ids])

        # Audit log
        try:
            from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

            await SecurityAuditService().log_event(
                session=session,
                event_type=AuditEvent.WIKI_DELETED,
                user_id=deleted_by.id,
                resource_type="WikiPage",
                resource_id=page.id,
                project_id=None,
                details={
                    "slug": page.slug,
                    "title": page.title,
                    "cascade_children": cascade_children,
                    "deleted_page_ids": deleted_ids,
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug("Audit logging skipped for wiki page delete %d", page.id)

        return deleted_ids

    async def find_deleted_page(self, session: AsyncSession, project_id: int, slug: str) -> WikiPage:
        """The most recently deleted page with *slug* in project *project_id*'s wiki.

        Slugs are unique among live pages only, so a page created, deleted,
        created again and deleted again leaves two in the trash: the latest
        deletion is the one a restore by slug means.
        """
        stmt = (
            select(WikiPage)
            .join(Wiki, WikiPage.wiki_id == Wiki.id)
            .where(Wiki.project_id == project_id, WikiPage.slug == slug, WikiPage.deleted_at.is_not(None))
            .order_by(WikiPage.deleted_at.desc(), WikiPage.id.desc())
            .limit(1)
        )
        page = await session.scalar(stmt)
        if page is None:
            raise NotFoundError(f"Deleted wiki page '{slug}' not found")
        return page

    async def set_parent(self, session: AsyncSession, page: WikiPage, parent: WikiPage | None, actor: User) -> None:
        """Move *page* under *parent* (``None``: to the top level), as *actor*.

        Refused (``ValidationError``) when *parent* is the page itself or one
        of its descendants: the page would leave the tree.
        """
        await agent_write_guard.wiki_page_write(
            session, actor, Permission.MANAGE_WIKI, page, new_parent_id=parent.id if parent else None
        )
        if parent is not None:
            ancestor: WikiPage | None = parent
            while ancestor is not None:
                if ancestor.id == page.id:
                    raise ValidationError("A wiki page cannot be moved under itself or one of its subpages")
                ancestor = await session.get(WikiPage, ancestor.parent_id) if ancestor.parent_id is not None else None
        page.parent_id = parent.id if parent is not None else None
        await session.flush()

    async def set_protected(self, session: AsyncSession, page: WikiPage, protected: bool, actor: User) -> None:
        """Mark *page* protected or not, as *actor*."""
        await agent_write_guard.wiki_page_write(session, actor, Permission.MANAGE_WIKI, page)
        page.protected = protected
        await session.flush()

    async def restore_page(
        self,
        session: AsyncSession,
        page_id: int,
        *,
        project_id: int,
        actor: User,
        cascade: bool = True,
    ) -> list[int]:
        """Restore a soft-deleted wiki page of project *project_id*'s wiki.

        The page id often comes from a URL while the permission was checked on
        *project_id*: a page of another project's wiki is "not found", like a
        missing one.

        If cascade is True, co-deleted children (same deleted_at ±1s) are also restored.
        Raises ConflictError if an active page with the same slug exists.

        Returns list of restored page IDs.
        """
        await agent_write_guard.wiki_page_restore(session, actor, project_id)
        page = await self._get_page_by_id_include_deleted(session, page_id)
        page_project_id = (
            await session.scalar(select(Wiki.project_id).where(Wiki.id == page.wiki_id)) if page is not None else None
        )
        if page is None or page.deleted_at is None or page_project_id != project_id:
            raise NotFoundError("Deleted wiki page not found")

        # Check slug conflict
        existing = await self._get_page_by_slug(session, page.wiki_id, page.slug)
        if existing is not None:
            raise ConflictError(f"A page with slug '{page.slug}' already exists")

        restored_ids: list[int] = [page.id]
        deleted_at = page.deleted_at
        deleted_by_id = page.deleted_by_id

        page.deleted_at = None
        page.deleted_by_id = None

        if cascade:
            # Find co-deleted children (same timestamp ±1 second, same deleter)
            lower = deleted_at - timedelta(seconds=1)
            upper = deleted_at + timedelta(seconds=1)
            cascade_conditions = [
                WikiPage.wiki_id == page.wiki_id,
                WikiPage.id != page.id,
                WikiPage.deleted_at.isnot(None),
                WikiPage.deleted_at >= lower,
                WikiPage.deleted_at <= upper,
            ]
            if deleted_by_id is not None:
                cascade_conditions.append(WikiPage.deleted_by_id == deleted_by_id)
            stmt = select(WikiPage).where(*cascade_conditions)
            result = await session.execute(stmt)
            candidates = list(result.scalars().all())
            # Only the page's own subpages deleted with it come back: another
            # page deleted in the same second (by the same person) is not part
            # of this restore, and may even be an older page with this slug.
            by_parent: dict[int | None, list[WikiPage]] = {}
            for candidate in candidates:
                by_parent.setdefault(candidate.parent_id, []).append(candidate)
            taken = {page.slug}
            queue = [page.id]
            while queue:
                for child in by_parent.get(queue.pop(), []):
                    if child.slug in taken or await self._get_page_by_slug(session, child.wiki_id, child.slug):
                        continue  # a live page holds the slug now; this one stays in the trash
                    taken.add(child.slug)
                    child.deleted_at = None
                    child.deleted_by_id = None
                    restored_ids.append(child.id)
                    queue.append(child.id)

        await session.flush()

        # Audit log
        try:
            from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

            await SecurityAuditService().log_event(
                session=session,
                event_type=AuditEvent.WIKI_RESTORED,
                user_id=None,
                resource_type="WikiPage",
                resource_id=page.id,
                project_id=None,
                details={
                    "slug": page.slug,
                    "title": page.title,
                    "cascade": cascade,
                    "restored_page_ids": restored_ids,
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug("Audit logging skipped for wiki page restore %d", page.id)

        return restored_ids

    async def list_deleted_pages(self, session: AsyncSession, project_id: int) -> list[WikiPage]:
        """List all soft-deleted pages for a project (trash view)."""
        wiki = await self._get_wiki(session, project_id)
        if wiki is None:
            return []

        stmt = (
            select(WikiPage)
            .where(WikiPage.wiki_id == wiki.id, WikiPage.deleted_at.isnot(None))
            .order_by(WikiPage.deleted_at.desc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def hard_delete_expired_pages(
        self,
        session: AsyncSession,
        retention_days: int = 90,
    ) -> WikiTrashPurge:
        """Permanently delete the pages that have been in the trash longer than *retention_days*.

        Versions, comments, watchers, tags and the page's stored links go by
        the database's cascades; links from other texts to the page turn into
        unresolved ones. Attachments have no foreign key to their container,
        so the page's attachments and those of its comments are deleted here.
        Their files are returned rather than removed: the caller deletes them
        once the transaction has committed, so a rollback never leaves rows
        pointing at missing files.
        """
        from specivo.models.attachment import Attachment
        from specivo.models.journal import Journal
        from specivo.services.attachment_service import AttachmentService

        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        expired_ids = list(
            (
                await session.scalars(
                    select(WikiPage.id)
                    .where(WikiPage.deleted_at.isnot(None), WikiPage.deleted_at < cutoff)
                    .order_by(WikiPage.id)
                )
            ).all()
        )
        if not expired_ids:
            return WikiTrashPurge(page_ids=[], files=[])

        comment_ids = select(Journal.id).where(id_in(Journal.wiki_page_id, expired_ids))
        owned = (Attachment.container_type == "WikiPage") & id_in(Attachment.container_id, expired_ids)
        owned |= (Attachment.container_type == "Journal") & Attachment.container_id.in_(comment_ids)
        attachments = (await session.execute(select(Attachment.id, Attachment.disk_filename).where(owned))).all()

        if attachments:
            await session.execute(delete(Attachment).where(id_in(Attachment.id, [a.id for a in attachments])))
        await session.execute(delete(WikiPage).where(id_in(WikiPage.id, expired_ids)))
        await session.flush()

        # Bulk deletes are invisible to the session events that keep search in
        # step, so drop whatever the index still holds for the attachments.
        await sync_sources(session, [(SearchSourceType.ATTACHMENT, a.id) for a in attachments])

        files = [AttachmentService()._file_path(a.disk_filename) for a in attachments]
        logger.info("Purged %d wiki pages and %d attachments from the trash", len(expired_ids), len(files))
        return WikiTrashPurge(page_ids=expired_ids, files=files)

    async def list_pages(self, session: AsyncSession, project_id: int) -> list[WikiPageSummary]:
        """The live pages of a project's wiki, by title, as summaries (trees, pickers, page lists).

        Pages in the trash are left out. Reads only the summary columns, as
        rows: no ORM object per page and no content.
        """
        stmt = (
            select(*_SUMMARY_COLUMNS)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(Wiki.project_id == project_id, WikiPage.deleted_at.is_(None))
            .order_by(WikiPage.title, WikiPage.id)
        )
        result = await session.execute(stmt)
        return [WikiPageSummary(*row) for row in result]

    async def get_page_history(
        self, session: AsyncSession, page_id: int, *, with_text: bool = False
    ) -> list[WikiContent]:
        """All content versions of a page, newest first, with their authors.

        The text of each version is not read unless *with_text*: a history list
        shows the version, author, date and comment, and a long page with a
        thousand versions would otherwise load all of its text. Reading
        ``text`` of a version loaded without it raises; load one version with
        :meth:`get_page_version` instead.
        """
        stmt = (
            select(WikiContent)
            .where(WikiContent.page_id == page_id)
            .options(selectinload(WikiContent.author))
            .order_by(WikiContent.version.desc())
        )
        if not with_text:
            stmt = stmt.options(defer(WikiContent.text, raiseload=True))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def get_page_version(self, session: AsyncSession, page_id: int, version: int) -> WikiContent:
        """Get a specific content version."""
        stmt = (
            select(WikiContent)
            .where(WikiContent.page_id == page_id, WikiContent.version == version)
            .options(selectinload(WikiContent.author))
        )
        result = await session.execute(stmt)
        content = result.scalar_one_or_none()
        if content is None:
            raise NotFoundError(f"Version {version} not found")
        return content

    async def rename_page(
        self,
        session: AsyncSession,
        page_id: int,
        new_title: str,
        lock_version: int,
        actor: User,
    ) -> WikiPage:
        """Rename a page as *actor*, creating a redirect from the old slug."""
        page = await self._get_page_by_id(session, page_id)
        if page is None:
            raise NotFoundError("Wiki page not found")
        await agent_write_guard.wiki_page_write(session, actor, Permission.MANAGE_WIKI, page)

        if page.lock_version != lock_version:
            raise ConflictError("Page has been modified by another user. Please refresh and try again.")

        old_slug = page.slug
        # A non-Latin title slugifies to an empty string; fall back to a stable,
        # unique, id-based slug so the page is never left unaddressable.
        new_slug = _slugify(new_title) or f"page-{page.id}"

        # Create a redirect from the old slug — but never a self-redirect, which
        # the id-based fallback can produce when the slug is unchanged.
        if new_slug != old_slug:
            redirect = WikiRedirect(
                wiki_id=page.wiki_id,
                title_from=old_slug,
                redirected_to=new_slug,
            )
            session.add(redirect)

        page.title = new_title
        page.slug = new_slug

        try:
            await session.flush()
        except IntegrityError as exc:
            msg = str(exc.orig).lower() if exc.orig else ""
            if "uq_wiki_pages_wiki_slug" in msg or "uq_wiki_pages_wiki_slug_active" in msg:
                raise AppError(
                    code="conflict",
                    message=f"A page with slug '{new_slug}' already exists",
                    status_code=409,
                ) from exc
            raise

        await session.refresh(page)
        return page

    @staticmethod
    def build_page_tree(pages: list[WikiPageSummary]) -> dict[int | None, list[WikiPageSummary]]:
        """Group pages by parent_id for tree rendering."""
        tree: dict[int | None, list[WikiPageSummary]] = {}
        for p in pages:
            tree.setdefault(p.parent_id, []).append(p)
        return tree

    # -----------------------------------------------------------------------
    # Private helpers
    # -----------------------------------------------------------------------

    async def _get_wiki(self, session: AsyncSession, project_id: int) -> Wiki | None:
        stmt = select(Wiki).where(Wiki.project_id == project_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _get_wiki_by_id(self, session: AsyncSession, wiki_id: int) -> Wiki | None:
        stmt = select(Wiki).where(Wiki.id == wiki_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _get_page_by_slug(self, session: AsyncSession, wiki_id: int, slug: str) -> WikiPage | None:
        stmt = select(WikiPage).where(
            WikiPage.wiki_id == wiki_id,
            WikiPage.slug == slug,
            WikiPage.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _get_page_by_id(self, session: AsyncSession, page_id: int) -> WikiPage | None:
        stmt = select(WikiPage).where(WikiPage.id == page_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _get_page_by_id_include_deleted(self, session: AsyncSession, page_id: int) -> WikiPage | None:
        """Like _get_page_by_id but does NOT filter out soft-deleted pages."""
        stmt = select(WikiPage).where(WikiPage.id == page_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _get_latest_content(self, session: AsyncSession, page_id: int) -> WikiContent | None:
        stmt = (
            select(WikiContent)
            .where(WikiContent.page_id == page_id)
            .options(selectinload(WikiContent.author))
            .order_by(WikiContent.version.desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _get_redirect(self, session: AsyncSession, wiki_id: int, slug: str) -> WikiRedirect | None:
        stmt = select(WikiRedirect).where(WikiRedirect.wiki_id == wiki_id, WikiRedirect.title_from == slug)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()
