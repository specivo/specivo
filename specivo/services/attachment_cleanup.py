"""Delete attachment rows and sweep unreferenced files from local storage."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime
from itertools import batched
from pathlib import Path

from sqlalchemy import Text, and_, any_, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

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


def _is_old_file(path: Path, cutoff: float) -> bool:
    try:
        return not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff
    except OSError:
        return False


def _old_files(directory: Path, cutoff: float) -> Iterator[Path]:
    if directory.is_symlink() or not directory.is_dir():
        return
    for path in directory.iterdir():
        if _FILE_STEM.fullmatch(path.stem) and _is_old_file(path, cutoff):
            yield path


def _remove_files(root: Path, paths: dict[str, Path], referenced: set[str], cutoff: float) -> int:
    return sum(
        unlink_stored_file(root, paths[key].relative_to(root), older_than=cutoff) for key in paths.keys() - referenced
    )


async def remove_unreferenced_attachment_files(session: AsyncSession, older_than: datetime) -> int:
    """Sweep finished UUID-named files older than the upload grace period.

    Run after committing any row cleanup. The plain attachment directory,
    meeting recordings and thumbnails are the only managed locations.
    """
    root = _attachments.upload_dir().resolve()
    cutoff = older_than.timestamp()
    count = 0
    for directory in (root, root / MEETING_MEDIA_SUBDIR):
        for batch in batched(_old_files(directory, cutoff), _BATCH_SIZE, strict=False):
            paths = {path.relative_to(root).as_posix(): path for path in batch}
            live = select(Attachment.disk_filename).where(Attachment.disk_filename.in_(paths))
            count += _remove_files(root, paths, set(await session.scalars(live)), cutoff)

    # A cached preview uses the payload's UUID regardless of its extension.
    stem = func.split_part(func.split_part(Attachment.disk_filename, "/", -1), ".", 1)
    thumbs = {path.stem: path for path in _old_files(root / THUMBNAIL_DIR, cutoff) if path.suffix == ".webp"}
    if thumbs:
        # A single typed array keeps this to one scan and one SQL parameter.
        live_thumbnails = select(stem).where(stem == any_(literal(list(thumbs), ARRAY(Text()))))
        count += _remove_files(root, thumbs, set(await session.scalars(live_thumbnails)), cutoff)
    return count
