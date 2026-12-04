"""AttachmentService — upload, download, delete, and list file attachments."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Request, UploadFile
from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.config import get_settings
from specivo.core.exceptions import NotFoundError
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import issue_ownership
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable

    from specivo.models.issue import Issue

logger = logging.getLogger(__name__)

# Thumbnails: a small WebP per image, made on first request and cached next to
# the uploads. The tiles under comments and on the Attachments tab show these
# instead of the full-size file.
THUMBNAIL_DIR = "thumbnails"
THUMBNAIL_CONTENT_TYPES: frozenset[str] = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
THUMBNAIL_MAX_SIDE = 320
# Pillow format names matching THUMBNAIL_CONTENT_TYPES; no other decoder is tried.
THUMBNAIL_FORMATS: tuple[str, ...] = ("PNG", "JPEG", "GIF", "WEBP")
# Images larger than this (in pixels) get no thumbnail: decoding them would
# take more memory than a preview is worth, and guards against pixel bombs.
THUMBNAIL_MAX_PIXELS = 25_000_000
# At most this many thumbnails are decoded at once per process: each decode
# holds a full image in memory and a worker thread.
THUMBNAIL_RENDER_SLOTS = 2
_render_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _render_slots() -> asyncio.Semaphore:
    """The semaphore bounding concurrent thumbnail renders, one per event loop."""
    loop = asyncio.get_running_loop()
    semaphore = _render_semaphores.get(loop)
    if semaphore is None:
        semaphore = _render_semaphores[loop] = asyncio.Semaphore(THUMBNAIL_RENDER_SLOTS)
    return semaphore


# Files of deleted attachments wait in the session until its transaction
# commits (see AttachmentService.delete); a rollback keeps them.
_UNLINK_KEY = "specivo.attachments.unlink_after_commit"

# Resolved lazily to avoid import-time get_settings() (breaks CI/test imports).
_upload_dir: Path | None = None
_max_file_size: int | None = None


def _get_upload_dir() -> Path:
    global _upload_dir
    if _upload_dir is None:
        _upload_dir = Path(get_settings().attachment_upload_dir)
    return _upload_dir


def _get_max_file_size() -> int:
    global _max_file_size
    if _max_file_size is None:
        _max_file_size = get_settings().attachment_max_size_mb * 1024 * 1024
    return _max_file_size


# Allowed MIME type allowlist (per Tracker_Attachments Section 5)
ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        # Images
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        # image/svg+xml removed: SVG can contain embedded JavaScript (XSS risk)
        # Documents
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/csv",
        # Archives
        "application/zip",
        "application/gzip",
        # Code / data
        "text/x-python",
        "text/x-ruby",
        "text/x-yaml",
        "text/yaml",
        "application/json",
        "text/xml",
        # text/html removed: inline HTML rendering enables XSS via uploaded files
        # Office
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        # Catch-all for tests / binary uploads
        "application/octet-stream",
    }
)


_audit = SecurityAuditService()


@dataclass(frozen=True)
class AttachmentUpload:
    """An uploaded file, and the issue history entry that records it (None off an issue)."""

    attachment: Attachment
    journal: Journal | None


class _NullWriter:
    """A write target that keeps nothing: a dry run reads the file but stores no copy."""

    def __enter__(self) -> _NullWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def write(self, data: bytes) -> int:
        return len(data)


class AttachmentService:
    """Service layer for file attachment operations."""

    def _make_disk_filename(self, original_filename: str) -> str:
        """Generate a UUID-based disk filename, preserving the original extension."""
        ext = Path(original_filename).suffix.lower()
        return f"{uuid.uuid4()}{ext}"

    @staticmethod
    def upload_dir() -> Path:
        """The directory attachment files are stored in (``ATTACHMENT_UPLOAD_DIR``)."""
        return _get_upload_dir()

    def _file_path(self, disk_filename: str) -> Path:
        """Return the absolute path for a given disk_filename."""
        return _get_upload_dir() / disk_filename

    def _thumbnail_path(self, disk_filename: str) -> Path:
        """Return where the thumbnail of a stored file is cached."""
        return _get_upload_dir() / THUMBNAIL_DIR / f"{Path(disk_filename).stem}.webp"

    async def _history_issue(self, session: AsyncSession, container_type: str, container_id: int) -> Issue | None:
        """The issue whose history records file changes on this container, if any.

        An issue records its own files and those of its comments. A private
        note's files are left out: the history entry would be readable by
        everyone who may read the issue, the note is not.
        """
        from specivo.models.issue import Issue

        if container_type == "Issue":
            return await session.get(Issue, container_id)
        if container_type == "Journal":
            comment = await session.get(Journal, container_id)
            if comment is None or comment.issue_id is None or comment.is_private:
                return None
            return await session.get(Issue, comment.issue_id)
        return None

    async def upload_from_path(
        self,
        session: AsyncSession,
        container_type: str,
        container_id: int,
        source_path: Path,
        original_filename: str,
        author: User,
        description: str | None = None,
        content_type: str | None = None,
        *,
        copy_file: bool = True,
        expected_sha256: str | None = None,
    ) -> Attachment:
        """Attach a file that already exists on disk.

        For migrations, where the bytes come from another tracker's storage
        rather than an HTTP upload. Differs from :meth:`upload` in three ways,
        each because the file is historical rather than newly offered:

        * The content-type allowlist is not applied. It governs what this
          instance accepts today; a file attached years ago in a source system
          predates that policy, and dropping it would lose data the operator
          asked to migrate.
        * The size limit is not applied, for the same reason.
        * ``copy_file=False`` does everything except write the copy. A dry-run
          import rolls its transaction back, but a file already written would
          stay written, so the copy is the one step it has to leave out. The
          bytes are still read, which is where the failures are.

        Size and hash are computed from the bytes actually copied rather than
        trusted from the source's own record, so a file that was truncated or
        replaced underneath the source database is described correctly here.

        The file is opened once, as a regular file and never through a link,
        and hashed while it is copied: what was hashed is what was stored.
        With *expected_sha256* (a bundle names its stored files by their
        hash, checked when it was scanned) a file whose bytes no longer match
        is refused, so one swapped between scan and load is not imported.

        Raises ``FileNotFoundError`` when the file does not exist, and
        ``OSError`` when it is not a regular file, cannot be read, or does not
        match *expected_sha256*.
        """
        import hashlib
        import os

        from specivo.core.files import open_regular

        upload_dir = _get_upload_dir()
        upload_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        filesize = 0
        partial = upload_dir / f".import-{uuid.uuid4().hex}.part"
        try:
            with open_regular(source_path) as handle:
                with partial.open("wb") if copy_file else _NullWriter() as out:
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
                        filesize += len(chunk)
                        out.write(chunk)
            content_hash = digest.hexdigest()
            if expected_sha256 is not None and content_hash != expected_sha256.lower():
                raise OSError(f"The file's content does not match its sha256 {expected_sha256}")

            filename = original_filename or source_path.name or "attachment"
            project_id = await self._resolve_project_id(session, container_type, container_id)
            if project_id is not None:
                filename = await self._unique_filename_in_project(session, project_id, filename, content_hash)

            disk_filename = self._make_disk_filename(filename)
            file_path = self._file_path(disk_filename)
            if copy_file:
                os.replace(partial, file_path)
        finally:
            partial.unlink(missing_ok=True)

        try:
            attachment = Attachment(
                container_type=container_type,
                container_id=container_id,
                filename=filename,
                disk_filename=disk_filename,
                content_type=content_type or "application/octet-stream",
                filesize=filesize,
                author_id=author.id,
                description=description,
                content_hash=content_hash,
            )
            session.add(attachment)
            await session.flush()
        except Exception:
            # Atomic cleanup: the copy is only wanted if the row lands.
            try:  # noqa: SIM105
                file_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        logger.debug(
            "Imported attachment %d (%s, %d bytes) onto %s/%d",
            attachment.id,
            filename,
            filesize,
            container_type,
            container_id,
        )
        return attachment

    async def upload(
        self,
        session: AsyncSession,
        container_type: str,
        container_id: int,
        file: UploadFile,
        author: User,
        description: str | None = None,
        request: Request | None = None,
        journal_id: int | None = None,
    ) -> AttachmentUpload:
        """Save file to disk, create a DB record, and record it in the issue's history.

        A file attached to an issue, or to a comment on one that is not a
        private note, is recorded in the issue's history as an
        ``attachment`` detail: in *journal_id* when the upload came with that
        edit or comment, or joins the batch whose first file was recorded
        there (see ``JournalService.upload_journal``), otherwise in a new
        entry. Files attached to wiki pages are not recorded.
        Imports go through :meth:`upload_from_path`, which records nothing:
        imported history carries its own attachment details.

        Raises ``ValueError`` for invalid file size or content type, and
        ``ValidationError`` for a *journal_id* that is not *author*'s entry on
        the issue. The file is deleted from disk if the DB insert fails
        (atomic cleanup).
        """
        from specivo.services.journal_service import JournalService

        journals = JournalService()
        issue = await self._history_issue(session, container_type, container_id)
        history: Journal | None = None
        if issue is not None and journal_id is not None:
            # Checked before any file is written.
            history = await journals.upload_journal(session, issue, author, journal_id)

        # Read the file content
        content = await file.read()
        filesize = len(content)

        if filesize > _get_max_file_size():
            raise ValueError(f"File size {filesize} exceeds maximum {_get_max_file_size()} bytes (50 MB)")

        content_type = file.content_type or "application/octet-stream"
        if content_type not in ALLOWED_CONTENT_TYPES:
            raise ValueError(
                f"Content type {content_type!r} is not allowed. "
                f"See attachment upload documentation for the allowed list."
            )

        original_filename = file.filename or "upload"

        # Ensure the upload directory exists
        _get_upload_dir().mkdir(parents=True, exist_ok=True)

        # Compute content hash
        import hashlib

        content_hash = hashlib.sha256(content).hexdigest()

        # Auto-rename if filename collides in the project (different content)
        project_id = await self._resolve_project_id(session, container_type, container_id)
        if project_id is not None:
            original_filename = await self._unique_filename_in_project(
                session,
                project_id,
                original_filename,
                content_hash,
            )

        disk_filename = self._make_disk_filename(original_filename)
        file_path = self._file_path(disk_filename)
        file_path.write_bytes(content)

        try:
            attachment = Attachment(
                container_type=container_type,
                container_id=container_id,
                filename=original_filename,
                disk_filename=disk_filename,
                content_type=content_type,
                filesize=filesize,
                author_id=author.id,
                description=description,
                content_hash=content_hash,
            )
            session.add(attachment)
            await session.flush()
        except Exception:
            # Atomic cleanup: remove the file if DB insert fails
            try:  # noqa: SIM105
                file_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        if issue is not None:
            history = await journals.record_attachment_added(
                session, issue, author, attachment.id, original_filename, history
            )
            await session.flush()

        logger.info(
            "Uploaded attachment %d (%s, %d bytes) to %s/%d by user %d",
            attachment.id,
            original_filename,
            filesize,
            container_type,
            container_id,
            author.id,
        )

        # Audit log
        try:
            project_id = await self._resolve_project_id(session, container_type, container_id)
            await _audit.log_event(
                session=session,
                event_type=AuditEvent.ATTACHMENT_UPLOADED,
                user_id=author.id,
                resource_type="Attachment",
                resource_id=attachment.id,
                project_id=project_id,
                details={
                    "filename": original_filename,
                    "content_type": content_type,
                    "filesize": filesize,
                    "container_type": container_type,
                    "container_id": container_id,
                    "has_description": description is not None,
                },
                request=request,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Audit logging skipped for attachment %d upload", attachment.id)

        return AttachmentUpload(attachment=attachment, journal=history)

    def stored_path(self, attachment: Attachment) -> Path:
        """Where *attachment*'s file is on disk (it may be gone; callers check)."""
        return self._file_path(attachment.disk_filename)

    async def download(self, attachment_id: int, session: AsyncSession) -> tuple[Path, str]:
        """Return ``(file_path, content_type)`` for streaming response.

        Raises ``NotFoundError`` if the attachment or file does not exist.
        """
        result = await session.execute(select(Attachment).where(Attachment.id == attachment_id))
        attachment = result.scalar_one_or_none()
        if attachment is None:
            raise NotFoundError(f"Attachment {attachment_id} not found")

        file_path = self._file_path(attachment.disk_filename)
        if not file_path.exists():
            raise NotFoundError(f"Attachment {attachment_id} file not found on disk")

        content_type = attachment.content_type or "application/octet-stream"
        return file_path, content_type

    async def delete(
        self,
        session: AsyncSession,
        attachment: Attachment,
        user: User | None = None,
        request: Request | None = None,
        history: Journal | None = None,
    ) -> Journal | None:
        """Delete the DB record, and the file on disk and its thumbnail once that is committed.

        The search index entry goes with the row (see ``search_index_service``).
        A file removed by *user* from an issue, or from a comment on one that
        is not a private note, is recorded in the issue's history under its
        name: in *history* when given (several changes saved together), else
        in a new entry. Returns the entry it was recorded in, if any.
        """
        file_path = self._file_path(attachment.disk_filename)
        thumb_path = self._thumbnail_path(attachment.disk_filename)
        att_id = attachment.id
        att_filename = attachment.filename
        att_container_type = attachment.container_type
        att_container_id = attachment.container_id

        await session.delete(attachment)
        await session.flush()

        recorded: Journal | None = None
        if user is not None:
            issue = await self._history_issue(session, att_container_type, att_container_id)
            if issue is not None:
                # The row is gone, so the issue's history keeps the file's name.
                from specivo.services.journal_service import JournalService

                recorded = await JournalService().record_attachment_removed(
                    session, issue, user, att_id, att_filename, history
                )
                await session.flush()

        # The file and its thumbnail are removed once the row's deletion is
        # committed; a rolled-back delete keeps them (see _unlink_committed).
        unlink_after_commit(session, [file_path, thumb_path])

        if att_container_type == MEETING_CONTAINER:  # a recording's name stays out of logs, as out of the audit
            logger.info("Deleted attachment id=%d (meeting recording)", att_id)
        else:
            logger.info("Deleted attachment id=%d filename=%r", att_id, att_filename)

        # Audit log
        try:
            project_id = await self._resolve_project_id(session, att_container_type, att_container_id)
            await _audit.log_event(
                session=session,
                event_type=AuditEvent.ATTACHMENT_DELETED,
                user_id=user.id if user else None,
                resource_type="Attachment",
                resource_id=att_id,
                project_id=project_id,
                # A meeting's recording is audited on the meeting, never by its name.
                details={
                    **({} if att_container_type == MEETING_CONTAINER else {"filename": att_filename}),
                    "container_type": att_container_type,
                    "container_id": att_container_id,
                },
                request=request,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Audit logging skipped for attachment %d delete", att_id)
        return recorded

    async def get_by_id(self, session: AsyncSession, attachment_id: int) -> Attachment:
        """Fetch an attachment by ID, eagerly loading author.

        Raises ``NotFoundError`` when not found.
        """
        result = await session.execute(
            select(Attachment).where(Attachment.id == attachment_id).options(selectinload(Attachment.author))
        )
        attachment = result.scalar_one_or_none()
        if attachment is None:
            raise NotFoundError(f"Attachment {attachment_id} not found")
        return attachment

    async def _resolve_project_id(
        self,
        session: AsyncSession,
        container_type: str,
        container_id: int,
    ) -> int | None:
        """Return the project_id for a container, or None."""
        from specivo.services.embedding_service import resolve_attachment_project_id

        return await resolve_attachment_project_id(session, container_type, container_id)

    async def _unique_filename_in_project(
        self,
        session: AsyncSession,
        project_id: int,
        filename: str,
        content_hash: str,
    ) -> str:
        """Return a unique filename within the project.

        If a file with the same name and same hash exists, return the name as-is.
        If a file with the same name but different hash exists, append _1, _2, etc.
        """
        existing = await self._get_project_attachments_by_name(
            session,
            project_id,
            filename,
        )
        if not existing:
            return filename

        # Same content already uploaded with this name — keep it
        for att in existing:
            if att.content_hash == content_hash:
                return filename

        # Different content — find next available suffix
        stem, dot, ext = filename.rpartition(".")
        if not dot:
            stem, ext = filename, ""

        n = 1
        while True:
            candidate = f"{stem}_{n}.{ext}" if ext else f"{stem}_{n}"
            conflict = await self._get_project_attachments_by_name(
                session,
                project_id,
                candidate,
            )
            if not conflict:
                return candidate
            # Check if any conflict has same hash (reuse that name)
            for att in conflict:
                if att.content_hash == content_hash:
                    return candidate
            n += 1

    async def _get_project_attachments_by_name(
        self,
        session: AsyncSession,
        project_id: int,
        filename: str,
    ) -> list[Attachment]:
        """Find attachments with a given filename across the project."""
        from specivo.models.issue import Issue
        from specivo.models.wiki import Wiki, WikiPage

        # Issue attachments
        issue_att = await session.execute(
            select(Attachment)
            .join(Issue, (Attachment.container_type == "Issue") & (Attachment.container_id == Issue.id))
            .where(Issue.project_id == project_id, Attachment.filename == filename)
        )
        # WikiPage attachments
        wiki_att = await session.execute(
            select(Attachment)
            .join(WikiPage, (Attachment.container_type == "WikiPage") & (Attachment.container_id == WikiPage.id))
            .join(Wiki, WikiPage.wiki_id == Wiki.id)
            .where(Wiki.project_id == project_id, Attachment.filename == filename)
        )
        return list(issue_att.scalars().all()) + list(wiki_att.scalars().all())

    @staticmethod
    def download_url(attachment_id: int) -> str:
        """Return the download URL of an attachment."""
        return f"/api/v1/attachments/{attachment_id}/download/"

    @staticmethod
    def thumbnail_url(attachment_id: int) -> str:
        """Return the URL of an image attachment's thumbnail."""
        return f"/api/v1/attachments/{attachment_id}/thumbnail/"

    async def visible_attachments_stmt(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
    ) -> Select[int, str, str, int] | None:
        """Select the issue and wiki-page attachments of *project* that *reader* may open.

        Rows are ``(id, filename, container_type, container_id)``, oldest
        first, so a caller folding them into a filename map lets the newest
        visible file win. Callers may narrow the statement further (for
        example to a single container) before executing it.

        - Wiki-page attachments take part only when *reader* holds
          ``view_wiki`` in the project and its wiki module is on.
        - Issue attachments take part only for issues *reader* may see,
          judged by ``IssueService.project_visible_issues_clause`` — the
          predicate behind the project issue list.
        - Admins see everything; the anonymous user sees nothing, matching
          the API, which drops attachments from every anonymous response.

        Returns None when *reader* may open no attachment in the project.
        """
        from specivo.models.issue import Issue
        from specivo.models.wiki import Wiki, WikiPage
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import Permission, check_module_permission

        if reader.is_anonymous:
            return None

        branches: list[ColumnElement[bool]] = []

        issue_visibility = await IssueService().project_visible_issues_clause(session, reader, project)
        issue_branch = and_(Attachment.container_type == "Issue", Issue.project_id == project.id)
        if issue_visibility is not None:
            issue_branch = and_(issue_branch, issue_visibility)
        branches.append(issue_branch)

        if await check_module_permission(session, reader, project.id, Permission.VIEW_WIKI):
            branches.append(and_(Attachment.container_type == "WikiPage", Wiki.project_id == project.id))

        return (
            select(Attachment.id, Attachment.filename, Attachment.container_type, Attachment.container_id)
            .outerjoin(Issue, and_(Attachment.container_type == "Issue", Attachment.container_id == Issue.id))
            .outerjoin(
                WikiPage,
                and_(Attachment.container_type == "WikiPage", Attachment.container_id == WikiPage.id),
            )
            .outerjoin(Wiki, WikiPage.wiki_id == Wiki.id)
            .where(or_(*branches))
            .order_by(Attachment.created_at.asc(), Attachment.id.asc())
        )

    async def build_project_attachment_map(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
    ) -> dict[str, str]:
        """Build a filename → download URL map of the attachments *reader* may open in *project*.

        Used by the wiki markdown renderer to resolve inline image references.
        Only attachments from ``visible_attachments_stmt`` take part, so a
        filename never resolves to a file the reader could not download. If
        several visible attachments share a filename, the most recent wins.
        """
        stmt = await self.visible_attachments_stmt(session, project, reader)
        if stmt is None:
            return {}
        att_map: dict[str, str] = {}
        for att_id, filename, _container_type, _container_id in (await session.execute(stmt)).all():
            att_map[filename] = self.download_url(att_id)
        return att_map

    async def build_issue_attachment_map(
        self,
        session: AsyncSession,
        issue_id: int,
        reader: User,
        *,
        issue_visible: bool = False,
    ) -> dict[str, str]:
        """Build a filename → download URL map of one issue's attachments *reader* may open.

        Used to resolve bare-filename images and links in the issue's
        description and comments. Only files attached to the issue itself or
        to one of its comments take part — never files of another issue — and
        only when *reader* may see the issue (``can_view_container``). Files
        on a private note take part for admins only, as everywhere else. If
        several share a filename, the most recent wins. *issue_visible*: the
        caller has established that *reader* may see the issue (the issue
        page, which loaded it for them), so it is not checked again.
        """
        from specivo.models.journal import Journal

        if reader.is_anonymous:
            return {}
        if not issue_visible and not await self.can_view_container(session, reader, "Issue", issue_id):
            return {}

        journal_ids = select(Journal.id).where(Journal.issue_id == issue_id)
        if not acts_as_admin(reader):
            journal_ids = journal_ids.where(Journal.is_private.is_(False))

        rows = await session.execute(
            select(Attachment.id, Attachment.filename)
            .where(
                or_(
                    and_(Attachment.container_type == "Issue", Attachment.container_id == issue_id),
                    and_(Attachment.container_type == "Journal", Attachment.container_id.in_(journal_ids)),
                )
            )
            .order_by(Attachment.created_at.asc(), Attachment.id.asc())
        )
        return {filename: self.download_url(att_id) for att_id, filename in rows.all()}

    async def can_view_container(
        self,
        session: AsyncSession,
        user: User,
        container_type: str,
        container_id: int,
    ) -> bool:
        """Return whether *user* may open attachments of the given container.

        The per-container form of ``visible_attachments_stmt``:

        - ``Issue``: the issue is visible to *user*
          (``IssueService.project_visible_issues_clause``).
        - ``Journal``: an issue comment whose issue is visible and which is
          not a private note (private notes are shown to admins only).
          Comments on wiki pages carry no attachments outside admin access,
          as before.
        - ``WikiPage``: the page's project has the wiki module on and *user*
          holds ``view_wiki`` there (``check_module_permission``; the module
          binds admins too).
        - ``Meeting`` (a meeting's recording): never, administrators
          included. A recording is served only by the meeting's own routes
          (``.../meetings/{n}/media/stream/`` and ``.../download/``), which
          check the meeting and write its audit rows. Without this rule a
          global administrator would pass below.

        Admins may open everything else, the anonymous user nothing. A missing
        container or an unknown type answers False. With a project-limited API
        key, an admin's reach stops at the key's projects
        (``specivo.services.api_key_scope``).
        """
        from specivo.models.issue import Issue
        from specivo.models.journal import Journal
        from specivo.services.api_key_scope import is_global_admin
        from specivo.services.issue_service import IssueService

        if user.is_anonymous:
            return False

        own_rule = _OWN_VIEW_RULES.get(container_type)
        if own_rule is not None:
            return await own_rule(session, user, container_id)

        if is_global_admin(user):
            return True

        if container_type == "Journal":
            row = (
                await session.execute(select(Journal.issue_id, Journal.is_private).where(Journal.id == container_id))
            ).one_or_none()
            if row is None or row.issue_id is None or (row.is_private and not acts_as_admin(user)):
                return False
            issue_id = row.issue_id
        elif container_type == "Issue":
            issue_id = container_id
        else:
            return False

        project_id = (await session.execute(select(Issue.project_id).where(Issue.id == issue_id))).scalar_one_or_none()
        if project_id is None:
            return False
        project = await session.get(Project, project_id)
        if project is None:
            return False
        visibility = await IssueService().project_visible_issues_clause(session, user, project)
        stmt = select(Issue.id).where(Issue.id == issue_id)
        if visibility is not None:
            stmt = stmt.where(visibility)
        return (await session.execute(stmt)).scalar_one_or_none() is not None

    async def can_attach_to_container(
        self,
        session: AsyncSession,
        user: User,
        container_type: str,
        container_id: int,
        *,
        own_ids: Collection[int] = (),
    ) -> bool:
        """Return whether *user* may add files to a container they can already open.

        Core has no separate attachment permission, so adding a file takes the
        right to change the container:

        - ``Issue``: ``edit_issues`` or ``add_issue_notes`` (a file is sent
          with an edit or a comment), or ``add_issues`` on an issue *user*
          created or an agent created for them (``issue_ownership.created``),
          so a new issue's files can follow it in.
        - ``WikiPage``: ``manage_wiki``, the permission that edits pages.
        - ``Journal``: ``edit_notes``, or ``edit_own_notes`` on *user*'s own
          comment.
        - ``Meeting``: ``manage_meetings``. Only the meeting media route
          (``POST .../meetings/{n}/media/``) adds such a file; the generic
          upload route does not take this container.

        Callers check :meth:`can_view_container` first and answer 404 when it
        fails, so a hidden container is not disclosed. Admins pass (within an
        API key's project limit); the anonymous user never does, since none of
        these permissions is under its ceiling. *own_ids* are more users whose
        comments count as *user*'s own (an agent's, for the person it works
        for: ``agent_write_guard``). They do not reach issues: an agent's issue
        is its person's only through the person it records.
        """
        from specivo.models.issue import Issue
        from specivo.models.journal import Journal
        from specivo.services.permission_service import Permission, check_permission

        own = {user.id, *own_ids}

        async def holds(project_id: int, permission: Permission) -> bool:
            return await check_permission(user, project_id, permission, session)

        managed = {"WikiPage": Permission.MANAGE_WIKI, MEETING_CONTAINER: Permission.MANAGE_MEETINGS}.get(
            container_type
        )
        if managed is not None:
            project_id = await self._resolve_project_id(session, container_type, container_id)
            return project_id is not None and await holds(project_id, managed)

        if container_type == "Journal":
            journal = (
                await session.execute(
                    select(Journal.user_id, Issue.project_id)
                    .join(Issue, Issue.id == Journal.issue_id)
                    .where(Journal.id == container_id)
                )
            ).one_or_none()
            if journal is None:
                return False
            if await holds(journal.project_id, Permission.EDIT_NOTES):
                return True
            return journal.user_id in own and await holds(journal.project_id, Permission.EDIT_OWN_NOTES)

        if container_type == "Issue":
            issue = (
                await session.execute(
                    select(Issue.project_id, Issue.author_id, Issue.on_behalf_of_id).where(Issue.id == container_id)
                )
            ).one_or_none()
            if issue is None:
                return False
            for permission in (Permission.EDIT_ISSUES, Permission.ADD_ISSUE_NOTES):
                if await holds(issue.project_id, permission):
                    return True
            created = issue_ownership.created(user, author_id=issue.author_id, on_behalf_of_id=issue.on_behalf_of_id)
            return created and await holds(issue.project_id, Permission.ADD_ISSUES)

        return False

    async def can_change_attachment(
        self, session: AsyncSession, user: User, attachment: Attachment, *, own_ids: Collection[int] = ()
    ) -> bool:
        """Return whether *user* may delete *attachment* or edit its description and metadata.

        The upload rules (:meth:`can_attach_to_container`) apply: the file's
        author may change it while they still hold the right to add files to
        its container. Anyone else's file takes the right to manage the
        container's files: ``edit_issues`` on an issue, ``manage_wiki`` on a
        wiki page, ``edit_notes`` on a comment. Administrators pass, within an
        API key's project limit.

        A meeting's media file is changed only through the meeting
        (``.../meetings/{n}/media/``), which records the deletion on the
        meeting and keeps its transcript: refused here for everyone.

        Callers check :meth:`get_visible` first, which answers 404 for a file
        *user* may not open. *own_ids*: see :meth:`can_attach_to_container`.
        """
        if user.is_anonymous or attachment.container_type == MEETING_CONTAINER:
            return False
        if attachment.author_id in {user.id, *own_ids}:
            return await self.can_attach_to_container(
                session, user, attachment.container_type, attachment.container_id, own_ids=own_ids
            )

        from specivo.services.permission_service import Permission, check_permission

        project_id = await self._resolve_project_id(session, attachment.container_type, attachment.container_id)
        if project_id is None:
            return False
        manage = {
            "Issue": Permission.EDIT_ISSUES,
            "WikiPage": Permission.MANAGE_WIKI,
            "Journal": Permission.EDIT_NOTES,
        }.get(attachment.container_type)
        return manage is not None and await check_permission(user, project_id, manage, session)

    async def get_visible(self, session: AsyncSession, attachment_id: int, user: User) -> Attachment:
        """Fetch an attachment *user* may open, eagerly loading author.

        Raises ``NotFoundError`` — the same error as for a missing id — when
        the attachment does not exist or its container is hidden from *user*,
        so ids of hidden files cannot be probed.

        A meeting's recording is never one: every generic route built on this
        (metadata, download, thumbnail, change, delete) answers 404 for it, to
        administrators too, exactly as for a missing id, so none of them
        serves a recording around the meeting's own routes and their audit,
        or tells that one exists.
        """
        attachment = await self.get_by_id(session, attachment_id)
        if attachment.container_type == MEETING_CONTAINER or not await self.can_view_container(
            session, user, attachment.container_type, attachment.container_id
        ):
            raise NotFoundError(f"Attachment {attachment_id} not found")
        return attachment

    async def update_description(
        self,
        session: AsyncSession,
        attachment: Attachment,
        new_description: str | None,
        user: User,
        request: Request | None = None,
    ) -> Attachment:
        """Update an attachment's description; the session events re-index it.

        Args:
            session: Async DB session.
            attachment: The attachment to update.
            new_description: New description text (or None to clear).
            user: The user performing the update.
            request: Optional request for audit batching.

        Returns:
            The updated attachment.
        """
        old_description = attachment.description
        attachment.description = new_description
        await session.flush()

        # Audit log
        try:
            project_id = await self._resolve_project_id(session, attachment.container_type, attachment.container_id)
            await _audit.log_event(
                session=session,
                event_type=AuditEvent.ATTACHMENT_UPDATED,
                user_id=user.id,
                resource_type="Attachment",
                resource_id=attachment.id,
                project_id=project_id,
                # Whether there was a description, not its text: the audit log holds no body text.
                details={
                    "had_description": bool(old_description),
                    "has_description": bool(new_description),
                    "filename": attachment.filename,
                    "updated_by": user.login,
                },
                request=request,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Audit logging skipped for attachment %d description update", attachment.id)

        # Refresh to reload attributes expired by flush (prevents MissingGreenlet
        # when the caller accesses updated_at or other columns in async context).
        await session.refresh(attachment)
        return attachment

    async def list_for_container(
        self,
        session: AsyncSession,
        container_type: str,
        container_id: int,
    ) -> list[Attachment]:
        """List attachments for a given container entity, ordered by created_at."""
        result = await session.execute(
            select(Attachment)
            .where(
                Attachment.container_type == container_type,
                Attachment.container_id == container_id,
            )
            .options(selectinload(Attachment.author))
            .order_by(Attachment.created_at.asc())
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Thumbnails
    # ------------------------------------------------------------------

    @staticmethod
    def has_thumbnail(attachment: Attachment) -> bool:
        """Whether the attachment is an image a thumbnail can be made of."""
        return (attachment.content_type or "") in THUMBNAIL_CONTENT_TYPES

    async def thumbnail(self, attachment: Attachment) -> Path:
        """Return the path of *attachment*'s thumbnail, making it on first use.

        Raises ``NotFoundError`` when the file is not an image, is missing on
        disk, cannot be decoded or is larger than ``THUMBNAIL_MAX_PIXELS``.
        """
        if not self.has_thumbnail(attachment):
            raise NotFoundError(f"Attachment {attachment.id} has no thumbnail")
        target = self._thumbnail_path(attachment.disk_filename)
        if target.is_file():
            return target
        source = self._file_path(attachment.disk_filename)
        if not source.is_file():
            raise NotFoundError(f"Attachment {attachment.id} file not found on disk")
        async with _render_slots():
            if target.is_file():  # made by a request that held the slot before this one
                return target
            try:
                await asyncio.to_thread(_render_thumbnail, source, target)
            except Exception as exc:
                # An undecodable or crafted file can make a decoder raise almost
                # anything (OSError, SyntaxError, EOFError, struct.error,
                # ZeroDivisionError...); _render_thumbnail raises ValueError for
                # one that is too large. None of it is the reader's fault: no thumbnail.
                logger.info("No thumbnail for attachment %d: %s: %s", attachment.id, type(exc).__name__, exc)
                raise NotFoundError(f"Attachment {attachment.id} has no thumbnail") from exc
        return target

    # ------------------------------------------------------------------
    # Comment attachments
    # ------------------------------------------------------------------

    async def comment_attachments(
        self,
        session: AsyncSession,
        journals: Iterable[Journal],
        reader: User,
    ) -> dict[int, list[Attachment]]:
        """The files attached to each of *journals* that *reader* may open, oldest first.

        For journals of an issue the caller has already found visible to
        *reader*. As ``can_view_container`` decides for a single comment: the
        anonymous user gets none, and a private note's files are shown to
        admins only. Journals without files are left out of the result.
        """
        if reader.is_anonymous:
            return {}
        ids = [j.id for j in journals if acts_as_admin(reader) or not j.is_private]
        if not ids:
            return {}
        rows = await session.execute(
            select(Attachment)
            .where(Attachment.container_type == "Journal", Attachment.container_id.in_(ids))
            .order_by(Attachment.created_at.asc(), Attachment.id.asc())
        )
        by_journal: dict[int, list[Attachment]] = {}
        for attachment in rows.scalars().all():
            by_journal.setdefault(attachment.container_id, []).append(attachment)
        return by_journal


def _render_thumbnail(source: Path, target: Path) -> None:
    """Write a WebP thumbnail of the image at *source* to *target* (runs in a worker thread).

    The longest side is scaled down to ``THUMBNAIL_MAX_SIDE``; the tile crops
    it with CSS. The EXIF orientation is applied, transparency is kept and an
    animated image gives its first frame. Written to a temporary name and
    moved into place, so a concurrent reader never sees half a file.
    """
    from PIL import Image, ImageOps

    try:
        # Only the decoders for the types a thumbnail is offered for: the
        # declared content type comes from the client, so without this a file
        # sent as image/png could reach any of Pillow's other format plugins.
        opened = Image.open(source, formats=THUMBNAIL_FORMATS)
    except Image.DecompressionBombError as exc:
        raise ValueError(str(exc)) from exc
    except SyntaxError as exc:
        # Some Pillow plugins report a malformed header as SyntaxError.
        raise ValueError(f"image could not be decoded: {exc}") from exc
    with opened:
        width, height = opened.size
        if width * height > THUMBNAIL_MAX_PIXELS:
            raise ValueError(f"image of {width}x{height} pixels is too large for a thumbnail")
        # JPEG: let the decoder scale down while reading, much cheaper than a full decode.
        opened.draft("RGB", (THUMBNAIL_MAX_SIDE, THUMBNAIL_MAX_SIDE))
        image = ImageOps.exif_transpose(opened) or opened
        has_alpha = image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)
        image = image.convert("RGBA" if has_alpha else "RGB")
        image.thumbnail((THUMBNAIL_MAX_SIDE, THUMBNAIL_MAX_SIDE), Image.Resampling.LANCZOS)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{uuid.uuid4().hex}.part")
        try:
            image.save(partial, "WEBP", quality=80)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)


async def _can_view_wiki_page_files(session: AsyncSession, user: User, page_id: int) -> bool:
    """The page's project has the wiki module on and *user* holds ``view_wiki`` there (binds admins too)."""
    from specivo.models.wiki import Wiki, WikiPage
    from specivo.services.permission_service import Permission, check_module_permission

    project_id = await session.scalar(
        select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == page_id)
    )
    if project_id is None:
        return False
    return await check_module_permission(session, user, project_id, Permission.VIEW_WIKI)


async def _meeting_media_never(session: AsyncSession, user: User, meeting_id: int) -> bool:
    """A meeting's recording is never opened through the generic attachment routes (see ``can_view_container``)."""
    del session, user, meeting_id
    return False


#: Containers whose files follow a rule of their own, which binds administrators as well.
_OWN_VIEW_RULES: dict[str, Callable[[AsyncSession, User, int], Awaitable[bool]]] = {
    "WikiPage": _can_view_wiki_page_files,
    MEETING_CONTAINER: _meeting_media_never,
}


def unlink_after_commit(session: AsyncSession, paths: Iterable[Path]) -> None:
    """Remove *paths* from disk when *session*'s transaction commits, and keep them on a rollback.

    For the files of attachment rows the transaction deletes: removing them
    at once would leave the rows pointing at nothing if the commit failed.
    """
    _unlink_queue.extend(session, paths)


def _unlink_committed(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not delete attachment file %s: %s", path, exc)


#: Files of attachment rows deleted by the transaction, removed once the outermost
#: transaction commits; a rolled-back savepoint keeps the files of the rows it restored.
_unlink_queue: AfterCommitQueue[Path] = AfterCommitQueue(_UNLINK_KEY, _unlink_committed)
