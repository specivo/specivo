"""Verify attachment cleanup on project deletion and in the daily orphan sweep."""

from __future__ import annotations

import logging
import os
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.journal import Journal
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import attachment_cleanup, attachment_file_sweep, attachment_service
from specivo.services.attachment_cleanup import remove_orphan_attachment_rows
from specivo.services.attachment_file_sweep import FileSweepPolicy, sweep_unreferenced_attachment_files
from specivo.services.attachment_files import SWEEP_TRASH_DIR, unlink_stored_file
from specivo.services.attachment_service import THUMBNAIL_DIR, AttachmentService
from specivo.services.project_service import ProjectService
from tests.factories.meeting import add_meeting
from tests.integration.meeting_world import World, add_issue, build_world

pytestmark = pytest.mark.integration

_DELETE = FileSweepPolicy(mode="delete")
_TODAY = date(2026, 12, 18)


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


def _trashed(upload_dir: Path, path: Path, day: date = _TODAY) -> Path:
    return upload_dir / SWEEP_TRASH_DIR / day.isoformat() / path.relative_to(upload_dir)


def _payloads(upload_dir: Path) -> list[Path]:
    return [path for path in upload_dir.iterdir() if path.is_file()]


def _restore_from_trash(day: Path, upload_dir: Path) -> None:
    """The restore the guide gives: copy a day folder back over the attachments directory."""
    subprocess.run(["cp", "-al", "-n", f"{day}/.", str(upload_dir)], check=True)


def _cutoff() -> datetime:
    return utcnow() - timedelta(days=1)


@pytest.mark.asyncio(loop_scope="function")
async def test_nightly_row_sweep_leaves_files_to_the_file_sweep_which_moves_them_to_the_trash(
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
    await db_session.commit()
    assert await db_session.get(Attachment, orphan_id) is None
    assert all(path.is_file() for path in orphan_paths)  # the row sweep never removes files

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

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE, today=_TODAY)

    assert (result.removed, result.managed, result.referenced, result.unreferenced) == (5, 5, 1, 3)
    moved = (*orphan_paths, *stale)
    assert not any(path.exists() for path in moved)
    assert all(_trashed(upload_dir, path).is_file() for path in moved)
    assert all(path.is_file() for path in (*kept_paths, fresh, unmanaged, symlink, external))
    assert await remove_orphan_attachment_rows(db_session) == 0
    again = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE, today=_TODAY)
    assert (again.candidate_count, again.managed) == (0, 2)  # the trash is never swept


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
    """One attachment with a row (and its thumbnail), and *stale* old files without one."""
    issue = await add_issue(db, world, "Plan")
    await _attachment(db, "Issue", issue.id, world.user("author").id)
    await db.commit()
    return [_file(upload_dir / f"{uuid4()}.pdf", old=True) for _ in range(stale)]


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_off_leaves_every_file(
    db_session: AsyncSession, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    monkeypatch.setattr(get_settings(), "attachment_file_sweep", "off")

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff())

    assert result.mode == "off"
    assert (result.removed, result.candidate_count, result.aborted) == (0, 0, None)
    assert all(path.is_file() for path in stale)
    assert not (upload_dir / SWEEP_TRASH_DIR).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_dry_run_moves_nothing_and_logs_each_file(
    db_session: AsyncSession, world: World, upload_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    caplog.set_level(logging.INFO, logger=attachment_file_sweep.__name__)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), FileSweepPolicy(mode="dry_run"))

    assert (result.removed, result.aborted) == (0, None)
    assert [stored.relative for stored in result.candidates] == [Path(stale[0].name)]
    assert stale[0].is_file()
    assert not (upload_dir / SWEEP_TRASH_DIR).exists()
    assert f"would move to the trash {stale[0].name} (18 bytes, modified " in caplog.text
    assert "attachment fixture" not in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_dry_run_lists_files_then_the_brake_and_caps_the_list(
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _one_kept_and_stale(db_session, world, upload_dir, 3)
    monkeypatch.setattr(attachment_file_sweep, "DRY_RUN_LINES", 2)
    caplog.set_level(logging.INFO, logger=attachment_file_sweep.__name__)

    result = await sweep_unreferenced_attachment_files(
        db_session, _cutoff(), FileSweepPolicy(mode="dry_run", min_files=1)
    )

    assert result.aborted is not None
    messages = [(record.levelno, record.getMessage()) for record in caplog.records]
    assert [level for level, _ in messages] == [logging.INFO] * 3 + [logging.ERROR]
    assert all("would move to the trash" in text for _, text in messages[:2])
    assert messages[2][1] == "Attachment file sweep: ... and 1 more"
    assert "dry run: in delete mode this run would stop and move nothing: 3 of 4" in messages[3][1]
    assert len(_payloads(upload_dir)) == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_logs_path_size_and_mtime_of_each_moved_file(
    db_session: AsyncSession, world: World, upload_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    media = _file(upload_dir / MEETING_MEDIA_SUBDIR / f"{uuid4()}.mp3", old=True)
    modified = datetime.fromtimestamp(media.stat().st_mtime, UTC).isoformat(timespec="seconds")
    caplog.set_level(logging.INFO, logger=attachment_file_sweep.__name__)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE, today=_TODAY)

    assert result.removed == 2
    assert _trashed(upload_dir, media).is_file()
    assert f"moved to the trash {MEETING_MEDIA_SUBDIR}/{media.name} (18 bytes, modified {modified})" in caplog.text
    assert f"moved to the trash {stale[0].name} (18 bytes" in caplog.text
    assert str(upload_dir) not in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_folders_are_purged_by_age(db_session: AsyncSession, world: World, upload_dir: Path) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)
    policy = FileSweepPolicy(trash_days=14)
    await sweep_unreferenced_attachment_files(db_session, _cutoff(), policy, today=_TODAY)
    trashed = _trashed(upload_dir, stale[0])

    kept = await sweep_unreferenced_attachment_files(db_session, _cutoff(), policy, today=_TODAY + timedelta(days=13))
    assert (kept.purged, trashed.is_file()) == (0, True)
    purged = await sweep_unreferenced_attachment_files(db_session, _cutoff(), policy, today=_TODAY + timedelta(days=14))
    assert (purged.purged, trashed.exists()) == (1, False)


@pytest.mark.asyncio(loop_scope="function")
async def test_zero_trash_days_deletes_in_the_same_run(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 1)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), FileSweepPolicy(trash_days=0))

    assert (result.removed, result.purged) == (1, 1)
    assert not stale[0].exists()
    assert list((upload_dir / SWEEP_TRASH_DIR).iterdir()) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_files_moved_back_from_the_trash_are_served_again(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    """A sweep against a database that missed a row can be undone with the documented copy."""
    issue = await add_issue(db_session, world, "Plan")
    author_id = world.user("author").id
    await _attachment(db_session, "Issue", issue.id, author_id)
    lost = _file(upload_dir / f"{uuid4()}.pdf", old=True)
    await db_session.commit()
    await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE, today=_TODAY)
    assert not lost.exists()

    # The right database is back, then the files: cp -al -n .sweep-trash/<day>/. .
    restored = Attachment(
        container_type="Issue", container_id=issue.id, author_id=author_id, filename="r.pdf", disk_filename=lost.name
    )
    db_session.add(restored)
    await db_session.commit()
    day = upload_dir / SWEEP_TRASH_DIR / _TODAY.isoformat()
    _restore_from_trash(day, upload_dir)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE, today=_TODAY)

    assert result.removed == 0
    assert AttachmentService().stored_path(restored).is_file()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (FileSweepPolicy(min_files=1), "ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT (10%)"),
        (FileSweepPolicy(max_files=1), "ATTACHMENT_FILE_SWEEP_MAX_FILES (1)"),
    ],
)
async def test_file_sweep_stops_when_too_many_files_have_no_row(
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    caplog: pytest.LogCaptureFixture,
    policy: FileSweepPolicy,
    reason: str,
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 2)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), policy)

    assert result.aborted is not None
    assert result.removed == 0
    assert all(path.is_file() for path in stale)
    assert not (upload_dir / SWEEP_TRASH_DIR).exists()
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    # Payload files only: the kept one and the two stale ones; its thumbnail is not counted.
    assert "stopped, nothing moved to the trash: 2 of 3 attachment files have no row, 1 have one" in errors[0]
    assert reason in errors[0]


@pytest.mark.asyncio(loop_scope="function")
async def test_old_trash_is_not_purged_when_the_brake_fires(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    await _one_kept_and_stale(db_session, world, upload_dir, 2)
    old_day = upload_dir / SWEEP_TRASH_DIR / (_TODAY - timedelta(days=30)).isoformat()
    _file(old_day / f"{uuid4()}.pdf", old=True)

    result = await sweep_unreferenced_attachment_files(
        db_session, _cutoff(), FileSweepPolicy(min_files=1), today=_TODAY
    )

    assert result.aborted is not None
    assert result.purged == 0
    assert old_day.is_dir()


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_stops_at_the_first_trash_failure_with_one_error(
    db_session: AsyncSession, world: World, upload_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 3)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (upload_dir / SWEEP_TRASH_DIR).symlink_to(elsewhere, target_is_directory=True)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE, today=_TODAY)

    assert (result.removed, result.purged) == (0, 0)
    assert all(path.is_file() for path in stale)
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].startswith("Attachment file sweep stopped after moving 0 files: the trash cannot take files")
    assert _payloads(elsewhere) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_below_the_floor_still_cleans_a_small_instance(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    stale = await _one_kept_and_stale(db_session, world, upload_dir, 2)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE)

    assert (result.aborted, result.removed) == (None, 2)
    assert not any(path.exists() for path in stale)


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_stops_when_the_database_has_no_attachment_rows(
    db_session: AsyncSession, upload_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await db_session.execute(delete(Attachment))  # rolled back with the test
    stale = _file(upload_dir / f"{uuid4()}.pdf", old=True)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), FileSweepPolicy())

    assert result.aborted == "the database holds no attachment rows"
    assert stale.is_file()
    assert "the database holds no attachment rows" in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_file_sweep_stops_when_no_file_matches_any_row(
    db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    issue = await add_issue(db_session, world, "Plan")
    db_session.add(
        Attachment(
            container_type="Issue",
            container_id=issue.id,
            author_id=world.user("author").id,
            filename="elsewhere.pdf",
            disk_filename=f"{uuid4()}.pdf",  # its file is not on this disk
        )
    )
    await db_session.commit()
    stale = _file(upload_dir / f"{uuid4()}.pdf", old=True)

    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), FileSweepPolicy())

    assert result.aborted == "no file on disk matches any attachment row"
    assert stale.is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_a_row_added_after_the_scan_keeps_its_file(
    db_session: AsyncSession, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = await add_issue(db_session, world, "Plan")
    author_id = world.user("author").id
    await _attachment(db_session, "Issue", issue.id, author_id)
    late = _file(upload_dir / f"{uuid4()}.pdf", old=True)
    await db_session.commit()
    scan = attachment_file_sweep._scan

    async def scan_then_add_row(*args, **kwargs):
        result = await scan(*args, **kwargs)
        db_session.add(
            Attachment(
                container_type="Issue",
                container_id=issue.id,
                author_id=author_id,
                filename="l.pdf",
                disk_filename=late.name,
            )
        )
        await db_session.flush()
        return result

    monkeypatch.setattr(attachment_file_sweep, "_scan", scan_then_add_row)
    result = await sweep_unreferenced_attachment_files(db_session, _cutoff(), _DELETE)

    assert (result.candidate_count, result.removed) == (1, 0)
    assert late.is_file()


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


async def test_project_purge_batches_remove_files_and_leave_other_projects_alone(
    db_session: AsyncSession,
    world: World,
    _test_connection: AsyncConnection,
    upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.services import project_purge

    # The fixture binds all worker transactions to this test's rollback connection.
    monkeypatch.setattr(
        project_purge, "get_session_factory", lambda: async_sessionmaker(_test_connection, expire_on_commit=False)
    )
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    author = world.user("author")
    issue = await add_issue(db_session, world, "Purge plan")
    attachment = await _attachment(db_session, "Issue", issue.id, author.id)
    other_page = await _wiki_page(db_session, world.other.id)
    unrelated = await _attachment(db_session, "WikiPage", other_page.id, author.id)
    own_paths = AttachmentService().stored_paths(attachment)
    other_paths = AttachmentService().stored_paths(unrelated)
    project_id, own_id, other_id = world.project.id, attachment.id, unrelated.id
    await project_purge.request_purge(db_session, world.project, world.user("admin"), None)
    await db_session.commit()
    assert all(path.is_file() for path in own_paths)

    await project_purge.ProjectPurger(project_id, batch_size=1).run()

    assert await db_session.scalar(select(Attachment.id).where(Attachment.id == own_id)) is None
    assert await db_session.scalar(select(Attachment.id).where(Attachment.id == other_id)) == other_id
    assert not any(path.exists() for path in own_paths)
    assert all(path.is_file() for path in other_paths)
