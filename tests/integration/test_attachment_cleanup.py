"""Verify attachment cleanup on project deletion and in the daily orphan sweep."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.journal import Journal
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import attachment_cleanup, attachment_service
from specivo.services.attachment_cleanup import (
    FileSweepPolicy,
    remove_orphan_attachment_rows,
    remove_unreferenced_attachment_files,
)
from specivo.services.attachment_files import unlink_stored_file
from specivo.services.attachment_service import THUMBNAIL_DIR, AttachmentService
from specivo.services.project_service import ProjectService
from tests.factories.meeting import add_meeting
from tests.integration.meeting_world import World, add_issue, build_world

pytestmark = pytest.mark.integration

_DELETE = FileSweepPolicy(mode="delete")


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

    assert (await remove_unreferenced_attachment_files(db_session, cutoff, _DELETE)).removed == len(stale)
    assert not any(path.exists() for path in stale)
    assert all(path.is_file() for path in (*kept_paths, fresh, unmanaged, symlink, external))
    assert await remove_orphan_attachment_rows(db_session) == 0
    assert (await remove_unreferenced_attachment_files(db_session, cutoff, _DELETE)).removed == 0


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


async def _one_kept_and_stale(db: AsyncSession, world: World, upload_dir: Path, stale: int) -> list[Path]:
    """One file with a row and *stale* old files without one."""
    issue = await add_issue(db, world, "Plan")
    await _attachment(db, "Issue", issue.id, world.user("author").id)
    await db.commit()
    return [_file(upload_dir / f"{uuid4()}.pdf", old=True) for _ in range(stale)]


def _cutoff():
    return utcnow() - timedelta(days=1)


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_off_leaves_every_file(
    db_session: AsyncSession, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    monkeypatch.setattr(get_settings(), "attachment_file_sweep", "off")

    result = await remove_unreferenced_attachment_files(db_session, _cutoff())

    assert result.mode == "off"
    assert (result.removed, result.candidates, result.aborted) == (0, [], None)
    assert all(path.is_file() for path in stale)


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_dry_run_deletes_nothing_and_logs_each_file(
    db_session: AsyncSession, world: World, upload_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    caplog.set_level(logging.INFO, logger=attachment_cleanup.__name__)

    result = await remove_unreferenced_attachment_files(db_session, _cutoff(), FileSweepPolicy(mode="dry_run"))

    assert result.removed == 0
    assert [stored.relative for stored in result.candidates] == [Path(stale[0].name)]
    assert stale[0].is_file()
    assert f"would delete {stale[0].name} (18 bytes, modified " in caplog.text
    assert "attachment fixture" not in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_delete_logs_path_size_and_mtime_of_each_file(
    db_session: AsyncSession, world: World, upload_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    media = _file(upload_dir / MEETING_MEDIA_SUBDIR / f"{uuid4()}.mp3", old=True)
    modified = datetime.fromtimestamp(media.stat().st_mtime, UTC).isoformat(timespec="seconds")
    caplog.set_level(logging.INFO, logger=attachment_cleanup.__name__)

    result = await remove_unreferenced_attachment_files(db_session, _cutoff(), _DELETE)

    assert result.removed == 2
    assert not any(path.exists() for path in (*stale, media))
    assert f"deleted {MEETING_MEDIA_SUBDIR}/{media.name} (18 bytes, modified {modified})" in caplog.text
    assert f"deleted {stale[0].name} (18 bytes" in caplog.text
    assert str(upload_dir) not in caplog.text


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (FileSweepPolicy(min_files=1), "ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT (10%)"),
        (FileSweepPolicy(max_files=1), "ATTACHMENT_FILE_SWEEP_MAX_FILES (1)"),
    ],
)
async def test_file_sweep_aborts_when_too_many_files_have_no_row(
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    caplog: pytest.LogCaptureFixture,
    policy: FileSweepPolicy,
    reason: str,
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 2)

    result = await remove_unreferenced_attachment_files(db_session, _cutoff(), policy)

    assert result.aborted is not None
    assert result.removed == 0
    assert all(path.is_file() for path in stale)
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    # Two stale files and the kept one with its thumbnail are managed.
    assert "nothing deleted: 2 of 4 managed files have no row (2 referenced)" in errors[0].getMessage()
    assert reason in errors[0].getMessage()


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_below_the_floor_still_cleans_a_small_instance(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 2)

    result = await remove_unreferenced_attachment_files(db_session, _cutoff(), _DELETE)

    assert (result.aborted, result.removed) == (None, 2)
    assert not any(path.exists() for path in stale)


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_aborts_when_the_database_has_no_attachment_rows(
    db_session: AsyncSession, upload_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await db_session.execute(delete(Attachment))  # rolled back with the test
    stale = _file(upload_dir / f"{uuid4()}.pdf", old=True)

    result = await remove_unreferenced_attachment_files(db_session, _cutoff(), FileSweepPolicy(min_files=10))

    assert result.aborted == "the database holds no attachment rows"
    assert stale.is_file()
    assert "the database holds no attachment rows" in caplog.text


def test_committed_unlink_warns_and_keeps_a_path_outside_the_upload_dir(
    upload_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    outside = _file(tmp_path / "elsewhere" / f"{uuid4()}.pdf", old=True)
    inside = _file(upload_dir / f"{uuid4()}.pdf", old=True)

    attachment_service._unlink_committed([outside, inside])

    assert outside.is_file()
    assert not inside.exists()
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings == [f"Kept attachment file {outside.name}: its path is outside the upload directory"]
    assert "elsewhere" not in caplog.text
