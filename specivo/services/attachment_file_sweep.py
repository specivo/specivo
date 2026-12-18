"""Nightly sweep of attachment files that no row points at.

Only UUID-named files over the upload grace period in the managed
locations (the attachments directory, meeting recordings and cached
thumbnails) are candidates. The sweep counts everything before it touches a
file and stops, moving nothing, when the database and the files do not look
like they belong together. In ``delete`` mode the files are moved to a trash
folder per day under the attachments directory, purged after
``ATTACHMENT_SWEEP_TRASH_DAYS``, so a wrong sweep can be undone by moving them back.
"""

from __future__ import annotations

import logging
import re
import stat
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import chain
from pathlib import Path
from typing import Literal

from sqlalchemy import Text, any_, exists, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.models.attachment import Attachment
from specivo.services.attachment_files import (
    THUMBNAIL_DIR,
    SweepTrashError,
    purge_sweep_trash,
    quarantine_stored_file,
)
from specivo.services.attachment_service import AttachmentService

logger = logging.getLogger(__name__)

SweepMode = Literal["delete", "dry_run", "off"]

_BATCH_SIZE = 200
#: Most "would move" lines one dry run logs; the rest are counted.
DRY_RUN_LINES = 2000
_FILE_STEM = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# A cached preview uses the payload's UUID regardless of its extension.
_THUMBNAIL_STEM = func.split_part(func.split_part(Attachment.disk_filename, "/", -1), ".", 1)
_attachments = AttachmentService()


@dataclass(frozen=True, slots=True)
class FileSweepPolicy:
    """What the file sweep may do: its mode, the brake that stops it and how long the trash keeps files."""

    mode: SweepMode = "delete"
    max_share_percent: int = 10
    min_files: int = 25
    max_files: int = 1000
    trash_days: int = 14

    @classmethod
    def from_settings(cls) -> FileSweepPolicy:
        settings = get_settings()
        return cls(
            mode=settings.attachment_file_sweep,
            max_share_percent=settings.attachment_file_sweep_max_share_percent,
            min_files=settings.attachment_file_sweep_min_files,
            max_files=settings.attachment_file_sweep_max_files,
            trash_days=settings.attachment_sweep_trash_days,
        )


@dataclass(frozen=True, slots=True)
class StoredFile:
    """A managed file as the sweep found it."""

    relative: Path
    size: int
    mtime: float
    thumbnail: bool = False

    @property
    def key(self) -> str:
        """What a row names it by: its disk filename, or for a thumbnail the payload's UUID."""
        return self.relative.stem if self.thumbnail else self.relative.as_posix()


@dataclass(slots=True)
class FileSweepResult:
    """One sweep's counts. ``managed``, ``referenced`` and ``unreferenced`` count payload files only."""

    mode: SweepMode
    managed: int = 0
    referenced: int = 0
    unreferenced: int = 0
    candidates: list[StoredFile] = field(default_factory=list)
    removed: int = 0
    purged: int = 0
    aborted: str | None = None

    @property
    def candidate_count(self) -> int:
        """Files the sweep would take, thumbnails included."""
        return len(self.candidates)

    def add(self, files: Sequence[StoredFile], live: set[str], cutoff: float) -> None:
        found = [f for f in files if f.key not in live and f.mtime < cutoff]
        self.candidates.extend(found)
        payload = [f for f in files if not f.thumbnail]
        self.managed += len(payload)
        self.referenced += sum(f.key in live for f in payload)
        self.unreferenced += sum(not f.thumbnail for f in found)


def _stored_file(root: Path, path: Path, *, thumbnail: bool) -> StoredFile | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return StoredFile(path.relative_to(root), info.st_size, info.st_mtime, thumbnail)


def _managed_files(root: Path, directory: Path, *, thumbnail: bool = False) -> Iterator[StoredFile]:
    """UUID-named regular files of any age in one managed directory (never the sweep trash)."""
    if directory.is_symlink() or not directory.is_dir():
        return
    for path in directory.iterdir():
        if thumbnail and path.suffix != ".webp":
            continue
        if _FILE_STEM.fullmatch(path.stem) and (found := _stored_file(root, path, thumbnail=thumbnail)) is not None:
            yield found


async def _live_keys(session: AsyncSession, files: Iterable[StoredFile]) -> set[str]:
    """Keys of *files* that a row points at now."""
    names = [f.key for f in files if not f.thumbnail]
    stems = [f.key for f in files if f.thumbnail]
    live: set[str] = set()
    if names:
        live.update(await session.scalars(select(Attachment.disk_filename).where(Attachment.disk_filename.in_(names))))
    if stems:
        # The stem is computed, so no index helps: one typed array keeps it to one scan and one parameter.
        stmt = select(_THUMBNAIL_STEM).where(_THUMBNAIL_STEM == any_(literal(stems, ARRAY(Text()))))
        live.update(await session.scalars(stmt))
    return live


def _lookup_groups(files: Iterable[StoredFile]) -> Iterator[list[StoredFile]]:
    """Payload files in batches for an indexed ``IN``; every thumbnail in one group, one table scan."""
    thumbnails: list[StoredFile] = []
    batch: list[StoredFile] = []
    for stored in files:
        if stored.thumbnail:
            thumbnails.append(stored)
            continue
        batch.append(stored)
        if len(batch) == _BATCH_SIZE:
            yield batch
            batch = []
    if batch:
        yield batch
    if thumbnails:
        yield thumbnails


async def _scan(session: AsyncSession, root: Path, cutoff: float, mode: SweepMode) -> FileSweepResult:
    result = FileSweepResult(mode=mode)
    files = chain(
        _managed_files(root, root),
        _managed_files(root, root / MEETING_MEDIA_SUBDIR),
        _managed_files(root, root / THUMBNAIL_DIR, thumbnail=True),
    )
    for group in _lookup_groups(files):
        result.add(group, await _live_keys(session, group), cutoff)
    return result


def _abort_reason(result: FileSweepResult, has_rows: bool, policy: FileSweepPolicy) -> str | None:
    """Why taking the candidates looks like a database that does not match the files."""
    if not result.candidates:
        return None
    if not has_rows:
        return "the database holds no attachment rows"
    count = result.unreferenced
    if count and not result.referenced:
        return "no file on disk matches any attachment row"
    if count > policy.max_files:
        return f"more than ATTACHMENT_FILE_SWEEP_MAX_FILES ({policy.max_files}) files"
    if count > policy.min_files and count * 100 > policy.max_share_percent * result.managed:
        return (
            f"over ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT ({policy.max_share_percent}%) of the files"
            f" and more than ATTACHMENT_FILE_SWEEP_MIN_FILES ({policy.min_files})"
        )
    return None


def _log_file(action: str, stored: StoredFile) -> None:
    modified = datetime.fromtimestamp(stored.mtime, UTC).isoformat(timespec="seconds")
    logger.info("Attachment file sweep: %s %s (%d bytes, modified %s)", action, stored.relative, stored.size, modified)


def _list_dry_run(result: FileSweepResult) -> None:
    for stored in result.candidates[:DRY_RUN_LINES]:
        _log_file("would move to the trash", stored)
    if (more := result.candidate_count - DRY_RUN_LINES) > 0:
        logger.info("Attachment file sweep: ... and %d more", more)


def _log_abort(result: FileSweepResult) -> None:
    outcome = (
        "dry run: in delete mode this run would stop and move nothing"
        if result.mode == "dry_run"
        else "stopped, nothing moved to the trash"
    )
    logger.error(
        "Attachment file sweep %s: %d of %d attachment files have no row, %d have one, and %s."
        " Check that DATABASE_URL and the attachments directory belong together; if the files really"
        " are left over, raise the limit for one night or move them away by hand.",
        outcome,
        result.unreferenced,
        result.managed,
        result.referenced,
        result.aborted,
    )


async def _quarantine(session: AsyncSession, root: Path, result: FileSweepResult, cutoff: float, day: date) -> bool:
    """Move the candidates to the trash; False when the trash failed and the run stopped."""
    for group in _lookup_groups(result.candidates):
        # A row may have arrived since the scan. This query sees rows other
        # sessions committed meanwhile only because the session runs at READ
        # COMMITTED (PostgreSQL's default: a new snapshot per statement); under
        # REPEATABLE READ it would answer from the scan's snapshot.
        live = await _live_keys(session, group)
        for stored in group:
            if stored.key in live:
                continue
            try:
                moved = quarantine_stored_file(root, stored.relative, day, older_than=cutoff)
            except SweepTrashError as exc:
                logger.error(
                    "Attachment file sweep stopped after moving %d files: the trash cannot take files (%s)",
                    result.removed,
                    exc,
                )
                return False
            if moved:
                _log_file("moved to the trash", stored)
                result.removed += 1
    return True


def _purge_trash(root: Path, keep_days: int, today: date) -> int:
    purged = purge_sweep_trash(root, keep_days, today)
    for name, count in purged.items():
        logger.info("Attachment file sweep: purged trash folder %s (%d files)", name, count)
    return sum(purged.values())


async def sweep_unreferenced_attachment_files(
    session: AsyncSession, older_than: datetime, policy: FileSweepPolicy | None = None, *, today: date | None = None
) -> FileSweepResult:
    """Move UUID-named files older than *older_than* that no row points at to the sweep trash.

    Run after committing any row cleanup. ``dry_run`` logs the files and
    touches nothing; ``off`` does nothing. Old trash folders are purged only
    in ``delete`` mode and only when the brake did not fire.
    """
    policy = policy or FileSweepPolicy.from_settings()
    if policy.mode == "off":
        return FileSweepResult(mode="off")
    root = _attachments.upload_dir().resolve()
    cutoff = older_than.timestamp()
    result = await _scan(session, root, cutoff, policy.mode)
    has_rows = bool(await session.scalar(select(exists().select_from(Attachment))))
    result.aborted = _abort_reason(result, has_rows, policy)
    if policy.mode == "dry_run":
        _list_dry_run(result)
    elif not result.aborted:
        day = today or datetime.now(UTC).date()
        if await _quarantine(session, root, result, cutoff, day):
            result.purged = _purge_trash(root, policy.trash_days, day)
    if result.aborted:
        _log_abort(result)
    return result
