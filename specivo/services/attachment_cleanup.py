"""Delete attachment rows whose container is gone.

The files of such rows are left to the nightly file sweep
(:mod:`specivo.services.attachment_file_sweep`) unless a project deletion asks for them.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.sql_ids import id_in
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.attachment_service import AttachmentService, unlink_after_commit

_BATCH_SIZE = 200
_CONTAINER_IDS = {"Issue": Issue.id, "Journal": Journal.id, "WikiPage": WikiPage.id, MEETING_CONTAINER: Meeting.id}
_attachments = AttachmentService()


async def collect_project_attachment_ids(session: AsyncSession, project_id: int) -> list[int]:
    """Find attachments whose parents a project deletion may remove."""
    return list(await session.scalars(select(Attachment.id).where(_project_attachments(project_id))))


def _project_attachments(project_id: int) -> ColumnElement[bool]:
    issues = select(Issue.id).where(Issue.project_id == project_id)
    pages = select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project_id)
    comments = select(Journal.id).where(
        or_(Journal.project_id == project_id, Journal.issue_id.in_(issues), Journal.wiki_page_id.in_(pages))
    )
    meetings = select(Meeting.id).where(Meeting.project_id == project_id)
    return or_(
        and_(Attachment.container_type == "Issue", Attachment.container_id.in_(issues)),
        and_(Attachment.container_type == "WikiPage", Attachment.container_id.in_(pages)),
        and_(Attachment.container_type == "Journal", Attachment.container_id.in_(comments)),
        and_(Attachment.container_type == MEETING_CONTAINER, Attachment.container_id.in_(meetings)),
    )


async def remove_project_attachment_batch(session: AsyncSession, project_id: int, limit: int) -> int:
    """Remove one batch before its containers go, including their files after commit."""
    rows = (
        await session.scalars(
            select(Attachment)
            .where(_project_attachments(project_id))
            .order_by(Attachment.id)
            .limit(min(limit, _BATCH_SIZE))
            .with_for_update()
        )
    ).all()
    await _delete_rows(session, rows, unlink_files=True)
    return len(rows)


async def remove_orphan_attachment_rows(session: AsyncSession, *, only_ids: list[int] | None = None) -> int:
    """Remove attachment rows whose container has gone.

    With *only_ids* (a project deletion) their files go too, once the
    transaction commits. The nightly run removes rows only: their files then
    have no row, and the file sweep applies its mode, brake and trash to them.
    """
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
    return await _remove_rows(session, predicate, unlink_files=only_ids is not None)


async def _remove_rows(session: AsyncSession, predicate: ColumnElement[bool], *, unlink_files: bool) -> int:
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
        await _delete_rows(session, rows, unlink_files=unlink_files)
        count += len(rows)


async def _delete_rows(session: AsyncSession, rows: Sequence[Attachment], *, unlink_files: bool) -> None:
    paths: list[Path] = []
    for attachment in rows:
        paths.extend(_attachments.stored_paths(attachment))
        await session.delete(attachment)
    await session.flush()  # ORM flush listeners remove any search index entries.
    if unlink_files:
        unlink_after_commit(session, paths)
