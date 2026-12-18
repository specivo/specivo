"""The file sweep's brake, its trash helpers and the nightly task's summary line, without a database."""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from specivo.services.attachment_file_sweep import FileSweepPolicy, FileSweepResult, StoredFile, _abort_reason
from specivo.services.attachment_files import (
    SWEEP_TRASH_DIR,
    SweepTrashError,
    purge_sweep_trash,
    quarantine_stored_file,
)
from specivo.tasks.cleanup import _log_attachment_sweep

pytestmark = pytest.mark.unit

_NAME = "0b6f7c1e-2f4d-4a8e-9c1b-3d5e7f9a1b2c.pdf"
_DAY = date(2026, 12, 18)


def _result(unreferenced: int, managed: int, referenced: int, *, thumbnails: int = 0) -> FileSweepResult:
    candidates = [StoredFile(Path(f"{i}.pdf"), 1, 0.0) for i in range(unreferenced)]
    candidates += [StoredFile(Path(f"thumbnails/{i}.webp"), 1, 0.0, thumbnail=True) for i in range(thumbnails)]
    return FileSweepResult(
        mode="delete", managed=managed, referenced=referenced, unreferenced=unreferenced, candidates=candidates
    )


@pytest.mark.parametrize(
    ("result", "has_rows", "policy", "reason"),
    [
        pytest.param(_result(0, 10, 10), False, FileSweepPolicy(), None, id="no-rows-and-no-candidates"),
        pytest.param(_result(1, 10, 9), False, FileSweepPolicy(), "no attachment rows", id="no-rows"),
        pytest.param(_result(25, 26, 1), True, FileSweepPolicy(), None, id="count-equals-min-files"),
        pytest.param(_result(26, 27, 1), True, FileSweepPolicy(), "MAX_SHARE_PERCENT", id="past-min-files"),
        pytest.param(_result(30, 300, 270), True, FileSweepPolicy(), None, id="exactly-ten-percent"),
        pytest.param(_result(31, 300, 269), True, FileSweepPolicy(), "MAX_SHARE_PERCENT", id="over-ten-percent"),
        pytest.param(_result(1000, 10_000, 9000), True, FileSweepPolicy(), None, id="count-equals-max-files"),
        pytest.param(_result(1001, 100_000, 98_999), True, FileSweepPolicy(), "MAX_FILES (1000)", id="past-max"),
        pytest.param(_result(5, 5, 0), True, FileSweepPolicy(), "no file on disk matches", id="managed-equals-count"),
        pytest.param(_result(1, 1000, 999), True, FileSweepPolicy(max_files=0), "MAX_FILES (0)", id="max-files-0"),
        pytest.param(_result(0, 0, 0, thumbnails=3), True, FileSweepPolicy(), None, id="only-thumbnails"),
    ],
)
def test_abort_reason_at_the_limits(
    result: FileSweepResult, has_rows: bool, policy: FileSweepPolicy, reason: str | None
) -> None:
    found = _abort_reason(result, has_rows, policy)
    if reason is None:
        assert found is None
    else:
        assert found is not None
        assert reason in found


def test_candidate_count_includes_thumbnails() -> None:
    assert _result(2, 3, 1, thumbnails=2).candidate_count == 4


def test_task_summary_lists_a_dry_run(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="specivo.tasks.cleanup")
    files = _result(2, 3, 1)
    files.mode = "dry_run"
    _log_attachment_sweep(1, files)
    assert caplog.messages == [
        "Attachment orphan sweep: removed 1 rows; dry run, 2 unreferenced files would move to the trash"
    ]


def test_task_summary_counts_moved_and_purged_files(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="specivo.tasks.cleanup")
    files = FileSweepResult(mode="delete", removed=3, purged=4)
    _log_attachment_sweep(0, files)
    assert caplog.messages == [
        "Attachment orphan sweep: removed 0 rows, moved 3 unreferenced files to the trash, purged 4 older ones"
    ]


def test_task_summary_stays_quiet_when_nothing_happened(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="specivo.tasks.cleanup")
    _log_attachment_sweep(0, FileSweepResult(mode="delete"))
    _log_attachment_sweep(0, FileSweepResult(mode="off"))
    assert caplog.messages == []


def _old_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"payload")
    os.utime(path, (1_000_000, 1_000_000))
    return path


def test_quarantine_moves_a_file_into_the_day_folder_keeping_its_subdirectory(tmp_path: Path) -> None:
    source = _old_file(tmp_path / "meeting-media" / _NAME)

    assert quarantine_stored_file(tmp_path, Path("meeting-media", _NAME), _DAY, older_than=2_000_000)

    assert not source.exists()
    assert (tmp_path / SWEEP_TRASH_DIR / "2026-12-18" / "meeting-media" / _NAME).read_bytes() == b"payload"


def test_quarantine_refuses_a_fresh_file_a_symlink_and_an_unmanaged_place(tmp_path: Path) -> None:
    fresh = tmp_path / _NAME
    fresh.write_bytes(b"new")
    target = _old_file(tmp_path / "elsewhere" / "target.pdf")
    link = tmp_path / "meeting-media" / _NAME
    link.parent.mkdir()
    link.symlink_to(target)

    assert not quarantine_stored_file(tmp_path, Path(_NAME), _DAY, older_than=fresh.stat().st_mtime)
    assert not quarantine_stored_file(tmp_path, Path("meeting-media", _NAME), _DAY, older_than=2_000_000)
    assert not quarantine_stored_file(tmp_path, Path("elsewhere", "target.pdf"), _DAY, older_than=2_000_000)
    assert fresh.is_file()
    assert link.is_symlink()
    assert target.is_file()


def test_quarantine_never_overwrites_a_file_the_trash_already_holds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _old_file(tmp_path / _NAME)
    earlier = tmp_path / SWEEP_TRASH_DIR / _DAY.isoformat() / _NAME
    earlier.parent.mkdir(parents=True)
    earlier.write_bytes(b"earlier")

    assert not quarantine_stored_file(tmp_path, Path(_NAME), _DAY, older_than=2_000_000)

    assert source.read_bytes() == b"payload"
    assert earlier.read_bytes() == b"earlier"
    assert "the sweep trash already holds a file of that name" in caplog.text


@pytest.mark.parametrize("linked", [SWEEP_TRASH_DIR, f"{SWEEP_TRASH_DIR}/{_DAY.isoformat()}"])
def test_quarantine_refuses_a_trash_folder_replaced_with_a_symlink(tmp_path: Path, linked: str) -> None:
    source = _old_file(tmp_path / _NAME)
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    link = tmp_path / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(SweepTrashError):
        quarantine_stored_file(tmp_path, Path(_NAME), _DAY, older_than=2_000_000)

    assert source.is_file()
    assert list(elsewhere.rglob("*")) == []


def test_purge_removes_day_folders_by_age_and_leaves_anything_else(tmp_path: Path) -> None:
    trash = tmp_path / SWEEP_TRASH_DIR
    for day in (_DAY - timedelta(days=14), _DAY - timedelta(days=13)):
        _old_file(trash / day.isoformat() / _NAME)
        _old_file(trash / day.isoformat() / "thumbnails" / "x.webp")
    _old_file(trash / "notes" / "keep.txt")
    _old_file(trash / "2026-13-40" / "keep.txt")
    outside = _old_file(tmp_path / "outside" / "keep.txt")
    (trash / "2026-11-01").symlink_to(outside.parent, target_is_directory=True)

    assert purge_sweep_trash(tmp_path, 14, _DAY) == {"2026-12-04": 2}

    assert sorted(p.name for p in trash.iterdir()) == ["2026-11-01", "2026-12-05", "2026-13-40", "notes"]
    assert outside.is_file()


def test_purge_with_zero_days_empties_today_and_tolerates_no_trash(tmp_path: Path) -> None:
    assert purge_sweep_trash(tmp_path, 0, _DAY) == {}
    _old_file(tmp_path / SWEEP_TRASH_DIR / _DAY.isoformat() / _NAME)
    assert purge_sweep_trash(tmp_path, 0, _DAY) == {_DAY.isoformat(): 1}
