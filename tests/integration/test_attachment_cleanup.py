"""Verify attachment cleanup on project deletion and in the daily orphan sweep."""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.journal import Journal
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import attachment_cleanup, attachment_service
from specivo.services.attachment_cleanup import remove_orphan_attachment_rows, remove_unreferenced_attachment_files
from specivo.services.attachment_files import unlink_stored_file
from specivo.services.attachment_service import THUMBNAIL_DIR, AttachmentService
from specivo.services.project_service import ProjectService
from tests.factories.meeting import add_meeting
from tests.integration.meeting_world import World, add_issue, build_world

pytestmark = pytest.mark.integration


@pytest.fixture
def upload_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    directory = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", directory)
    return directory


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ATGC")


async def _wiki_page(db: AsyncSession, project_id: int) -> WikiPage:
    wiki = Wiki(project_id=project_id)
    db.add(wiki)
    await db.flush()
    page = WikiPage(wiki_id=wiki.id, title="Design notes", slug="design-notes")
    db.add(page)
    await db.flush()
    return page


def _file(path: Path, *, old: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"attachment fixture")
    if old:
        age = (utcnow() - timedelta(days=2)).timestamp()
        os.utime(path, (age, age))
    return path


async def _attachment(db: AsyncSession, kind: str, container_id: int, author_id: int) -> Attachment:
    name = f"{uuid4()}.png"
    attachment = Attachment(
        container_type=kind,
        container_id=container_id,
        author_id=author_id,
        filename="fixture.png",
        disk_filename=f"{MEETING_MEDIA_SUBDIR}/{name}" if kind == MEETING_CONTAINER else name,
    )
    db.add(attachment)
    await db.flush()
    for path in AttachmentService().stored_paths(attachment):
        _file(path, old=True)
    return attachment


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("roll_back", [False, True])
async def test_project_deletion_cleans_all_attachment_types_after_commit(
    db_session: AsyncSession, world: World, upload_dir: Path, roll_back: bool
) -> None:
    project_id = world.project.id
    author_id = world.user("author").id
    issue = await add_issue(db_session, world, "Plan")
    page = await _wiki_page(db_session, project_id)
    note = Journal(issue_id=issue.id, project_id=project_id, user_id=author_id, sequence=1, notes="Issue comment")
    wiki_note = Journal(
        wiki_page_id=page.id, project_id=project_id, user_id=author_id, sequence=1, notes="Wiki comment"
    )
    db_session.add_all([note, wiki_note])
    await db_session.flush()
    meeting = await add_meeting(db_session, project_id=project_id, author_id=author_id)
    recording = await _attachment(db_session, MEETING_CONTAINER, meeting.id, author_id)
    meeting.media_attachment_id = recording.id
    linked = [
        recording,
        await _attachment(db_session, "Issue", issue.id, author_id),
        await _attachment(db_session, "WikiPage", page.id, author_id),
        await _attachment(db_session, "Journal", note.id, author_id),
        await _attachment(db_session, "Journal", wiki_note.id, author_id),
    ]
    other_page = await _wiki_page(db_session, world.other.id)
    unrelated = await _attachment(db_session, "WikiPage", other_page.id, author_id)
    unrelated_id = unrelated.id
    doomed_ids = [attachment.id for attachment in linked]
    doomed_files = [path for attachment in linked for path in AttachmentService().stored_paths(attachment)]
    kept_files = AttachmentService().stored_paths(unrelated)
    await db_session.commit()

    transaction = await db_session.begin_nested()
    await ProjectService().delete(db_session, world.project)
    stmt = select(Attachment.id).where(Attachment.id.in_(doomed_ids))
    assert (await db_session.scalars(stmt)).all() == []
    assert all(path.is_file() for path in doomed_files)
    if roll_back:
        await transaction.rollback()
    else:
        await transaction.commit()
    await db_session.commit()

    assert set(await db_session.scalars(stmt)) == (set(doomed_ids) if roll_back else set())
    assert all(path.is_file() is roll_back for path in doomed_files)
    assert await db_session.get(Attachment, unrelated_id) is not None
    assert all(path.is_file() for path in kept_files)


@pytest.mark.asyncio(loop_scope="function")
async def test_sweep_removes_orphan_rows_and_old_unreferenced_managed_files(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    issue = await add_issue(db_session, world, "Plan")
    author_id = world.user("author").id
    kept = await _attachment(db_session, "Issue", issue.id, author_id)
    kept_paths = AttachmentService().stored_paths(kept)
    orphan = await _attachment(db_session, "Issue", 2**31 - 1, author_id)
    orphan_paths = AttachmentService().stored_paths(orphan)
    orphan_id = orphan.id
    await db_session.commit()

    assert await remove_orphan_attachment_rows(db_session) == 1
    assert await db_session.get(Attachment, orphan_id) is None
    assert all(path.is_file() for path in orphan_paths)
    await db_session.commit()
    assert not any(path.exists() for path in orphan_paths)

    stale = (
        _file(upload_dir / f"{uuid4()}.pdf", old=True),
        _file(upload_dir / MEETING_MEDIA_SUBDIR / f"{uuid4()}.mp3", old=True),
        _file(upload_dir / THUMBNAIL_DIR / f"{uuid4()}.webp", old=True),
    )
    fresh = _file(upload_dir / f"{uuid4()}.pdf")
    unmanaged = _file(upload_dir / "readme.txt", old=True)
    external = _file(upload_dir.parent / f"{uuid4()}.pdf", old=True)
    symlink = upload_dir / f"{uuid4()}.pdf"
    symlink.symlink_to(external)
    cutoff = utcnow() - timedelta(days=1)

    assert await remove_unreferenced_attachment_files(db_session, cutoff) == len(stale)
    assert not any(path.exists() for path in stale)
    assert all(path.is_file() for path in (*kept_paths, fresh, unmanaged, symlink, external))
    assert await remove_orphan_attachment_rows(db_session) == 0
    assert await remove_unreferenced_attachment_files(db_session, cutoff) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_files_of_an_issue_moved_after_collection_survive_project_deletion(
    db_session: AsyncSession, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = await add_issue(db_session, world, "Moving issue")
    author_id = world.user("author").id
    note = Journal(issue_id=issue.id, project_id=world.project.id, user_id=author_id, sequence=1, notes="Comment")
    db_session.add(note)
    await db_session.flush()
    attached = [
        await _attachment(db_session, "Issue", issue.id, author_id),
        await _attachment(db_session, "Journal", note.id, author_id),
    ]
    ids = {attachment.id for attachment in attached}
    paths = [path for attachment in attached for path in AttachmentService().stored_paths(attachment)]
    collect = attachment_cleanup.collect_project_attachment_ids

    async def collect_then_move(session: AsyncSession, project_id: int) -> list[int]:
        candidates = await collect(session, project_id)
        assert ids.issubset(candidates)
        issue.project_id = world.other.id
        issue.project_key = world.other.key
        note.project_id = world.other.id
        await session.flush()
        return candidates

    monkeypatch.setattr(attachment_cleanup, "collect_project_attachment_ids", collect_then_move)
    await ProjectService().delete(db_session, world.project)
    await db_session.commit()

    assert set(await db_session.scalars(select(Attachment.id).where(Attachment.id.in_(ids)))) == ids
    assert all(path.is_file() for path in paths)


@pytest.mark.parametrize("subdir", [MEETING_MEDIA_SUBDIR, THUMBNAIL_DIR])
def test_unlink_refuses_a_managed_subdirectory_replaced_with_a_symlink(upload_dir: Path, subdir: str) -> None:
    managed = upload_dir / subdir
    name = f"{uuid4()}.webp"
    original = _file(managed / name, old=True)
    outside = _file(upload_dir.parent / "other" / name, old=True)
    saved = managed.rename(upload_dir / "saved")
    managed.symlink_to(outside.parent, target_is_directory=True)

    assert not unlink_stored_file(upload_dir, original.relative_to(upload_dir), older_than=utcnow().timestamp())
    assert (saved / name).is_file()
    assert outside.is_file()
