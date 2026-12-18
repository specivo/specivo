"""Delete attachment rows and sweep unreferenced files from local storage."""

from __future__ import annotations

import logging
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import Literal

from sqlalchemy import Text, and_, any_, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.core.sql_ids import id_in
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.attachment_files import THUMBNAIL_DIR, unlink_stored_file
from specivo.services.attachment_service import AttachmentService, unlink_after_commit

_BATCH_SIZE = 200
_FILE_STEM = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_CONTAINER_IDS = {"Issue": Issue.id, "Journal": Journal.id, "WikiPage": WikiPage.id, MEETING_CONTAINER: Meeting.id}
_attachments = AttachmentService()
logger = logging.getLogger(__name__)


async def collect_project_attachment_ids(session: AsyncSession, project_id: int) -> list[int]:
    """Find attachments whose parents a project deletion may remove."""
    issues = select(Issue.id).where(Issue.project_id == project_id)
    pages = select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project_id)
    comments = select(Journal.id).where(
        or_(Journal.project_id == project_id, Journal.issue_id.in_(issues), Journal.wiki_page_id.in_(pages))
    )
    meetings = select(Meeting.id).where(Meeting.project_id == project_id)
    belongs = or_(
        and_(Attachment.container_type == "Issue", Attachment.container_id.in_(issues)),
        and_(Attachment.container_type == "WikiPage", Attachment.container_id.in_(pages)),
        and_(Attachment.container_type == "Journal", Attachment.container_id.in_(comments)),
        and_(Attachment.container_type == MEETING_CONTAINER, Attachment.container_id.in_(meetings)),
    )
    return list(await session.scalars(select(Attachment.id).where(belongs)))


async def remove_orphan_attachment_rows(session: AsyncSession, *, only_ids: list[int] | None = None) -> int:
    """Remove attachment rows whose container has gone, including their files after commit."""
    if only_ids == []:
        return 0
    missing_parent = or_(
        *(
            and_(
                Attachment.container_type == kind,
                ~exists(select(parent_id).where(parent_id == Attachment.container_id)),
            )
            for kind, parent_id in _CONTAINER_IDS.items()
        )
    )
    predicate = missing_parent if only_ids is None else and_(missing_parent, id_in(Attachment.id, only_ids))
    return await _remove_rows(session, predicate)


async def _remove_rows(session: AsyncSession, predicate: ColumnElement[bool]) -> int:
    count = 0
    after = 0
    while True:
        stmt = (
            select(Attachment)
            .where(predicate, Attachment.id > after)
            .order_by(Attachment.id)
            .limit(_BATCH_SIZE)
            .with_for_update()
        )
        rows = (await session.scalars(stmt)).all()
        if not rows:
            return count
        after = rows[-1].id
        paths: list[Path] = []
        for attachment in rows:
            paths.extend(_attachments.stored_paths(attachment))
            await session.delete(attachment)
        await session.flush()  # ORM flush listeners remove any search index entries.
        unlink_after_commit(session, paths)
        count += len(rows)


@dataclass(frozen=True, slots=True)
class FileSweepPolicy:
    """What the file sweep may do: its mode and the brake that stops it."""

    mode: Literal["delete", "dry_run", "off"] = "delete"
    max_share_percent: int = 10
    min_files: int = 25
    max_files: int = 1000

    @classmethod
    def from_settings(cls) -> FileSweepPolicy:
        settings = get_settings()
        return cls(
            mode=settings.attachment_file_sweep,
            max_share_percent=settings.attachment_file_sweep_max_share_percent,
            min_files=settings.attachment_file_sweep_min_files,
            max_files=settings.attachment_file_sweep_max_files,
        )


@dataclass(frozen=True, slots=True)
class _StoredFile:
    relative: Path
    size: int
    mtime: float


@dataclass(slots=True)
class FileSweepResult:
    """Counts of one file sweep; ``aborted`` names why the brake stopped it."""

    mode: str
    managed: int = 0
    referenced: int = 0
    candidates: list[_StoredFile] = field(default_factory=list)
    removed: int = 0
    aborted: str | None = None

    def add(self, files: dict[str, _StoredFile], live: set[str], cutoff: float) -> None:
        self.managed += len(files)
        self.referenced += len(live & files.keys())
        self.candidates.extend(f for key, f in files.items() if key not in live and f.mtime < cutoff)


def _stored_file(root: Path, path: Path) -> _StoredFile | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return _StoredFile(path.relative_to(root), info.st_size, info.st_mtime)


def _managed_files(root: Path, directory: Path) -> Iterator[_StoredFile]:
    """UUID-named regular files in one managed directory, of any age."""
    if directory.is_symlink() or not directory.is_dir():
        return
    for path in directory.iterdir():
        if _FILE_STEM.fullmatch(path.stem) and (found := _stored_file(root, path)) is not None:
            yield found


async def _scan(session: AsyncSession, root: Path, cutoff: float, mode: str) -> FileSweepResult:
    result = FileSweepResult(mode=mode)
    for directory in (root, root / MEETING_MEDIA_SUBDIR):
        for batch in batched(_managed_files(root, directory), _BATCH_SIZE, strict=False):
            files = {f.relative.as_posix(): f for f in batch}
            live = select(Attachment.disk_filename).where(Attachment.disk_filename.in_(files))
            result.add(files, set(await session.scalars(live)), cutoff)

    # A cached preview uses the payload's UUID regardless of its extension.
    stem = func.split_part(func.split_part(Attachment.disk_filename, "/", -1), ".", 1)
    thumbnails = (f for f in _managed_files(root, root / THUMBNAIL_DIR) if f.relative.suffix == ".webp")
    for batch in batched(thumbnails, _BATCH_SIZE, strict=False):
        files = {f.relative.stem: f for f in batch}
        # A single typed array keeps this to one scan and one SQL parameter.
        live = select(stem).where(stem == any_(literal(list(files), ARRAY(Text()))))
        result.add(files, set(await session.scalars(live)), cutoff)
    return result


def _abort_reason(result: FileSweepResult, has_rows: bool, policy: FileSweepPolicy) -> str | None:
    """Why deleting the candidates looks like a database that does not match the files."""
    count = len(result.candidates)
    if not count:
        return None
    if not has_rows:
        return "the database holds no attachment rows"
    if count > policy.max_files:
        return f"more than ATTACHMENT_FILE_SWEEP_MAX_FILES ({policy.max_files}) files"
    if count > policy.min_files and count * 100 > policy.max_share_percent * result.managed:
        return (
            f"over ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT ({policy.max_share_percent}%) of the managed files"
            f" and more than ATTACHMENT_FILE_SWEEP_MIN_FILES ({policy.min_files})"
        )
    return None


def _log_file(action: str, stored: _StoredFile) -> None:
    modified = datetime.fromtimestamp(stored.mtime, UTC).isoformat(timespec="seconds")
    logger.info("Attachment file sweep: %s %s (%d bytes, modified %s)", action, stored.relative, stored.size, modified)


def _remove_candidates(root: Path, result: FileSweepResult, cutoff: float) -> None:
    for stored in result.candidates:
        if result.mode == "dry_run":
            _log_file("would delete", stored)
        elif unlink_stored_file(root, stored.relative, older_than=cutoff):
            _log_file("deleted", stored)
            result.removed += 1


async def remove_unreferenced_attachment_files(
    session: AsyncSession, older_than: datetime, policy: FileSweepPolicy | None = None
) -> FileSweepResult:
    """Sweep finished UUID-named files older than the upload grace period.

    Run after committing any row cleanup. The plain attachment directory,
    meeting recordings and thumbnails are the only managed locations. The
    whole sweep is counted before anything goes, and deletes nothing when
    the files and the database look like they do not belong together.
    """
    policy = policy or FileSweepPolicy.from_settings()
    if policy.mode == "off":
        return FileSweepResult(mode=policy.mode)
    root = _attachments.upload_dir().resolve()
    cutoff = older_than.timestamp()
    result = await _scan(session, root, cutoff, policy.mode)
    has_rows = bool(await session.scalar(select(exists().select_from(Attachment))))
    result.aborted = _abort_reason(result, has_rows, policy)
    if result.aborted:
        logger.error(
            "Attachment file sweep aborted, nothing deleted: %d of %d managed files have no row (%d referenced)"
            " and %s. Check that DATABASE_URL and the attachments directory belong together, then raise the"
            " limit or remove the files by hand.",
            len(result.candidates),
            result.managed,
            result.referenced,
            result.aborted,
        )
        return result
    _remove_candidates(root, result, cutoff)
    return result
