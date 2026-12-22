"""The daily meeting media retention task: scheduled, registered, and run under its lock."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from celery.schedules import crontab

pytestmark = pytest.mark.unit


def test_the_task_runs_daily() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["expire-meeting-media"]
    assert entry["task"] == "specivo.tasks.meetings.expire_meeting_media"
    assert isinstance(entry["schedule"], crontab)
    assert "specivo.tasks.meetings.expire_meeting_media" in celery_app.tasks


@asynccontextmanager
async def _lock(acquired: bool):
    yield acquired


async def _run(*, acquired: bool) -> tuple[int, AsyncMock, MagicMock]:
    from specivo.tasks.meetings import _expire_meeting_media_async

    session = MagicMock()
    session.commit = AsyncMock()

    @asynccontextmanager
    async def fake_session():
        yield session

    expire = AsyncMock(return_value=3)
    with (
        patch("specivo.tasks.meetings.beat_lock", lambda *_a, **_k: _lock(acquired)),
        patch("specivo.tasks._async.task_session", fake_session),
        patch("specivo.services.meeting_media_service.MeetingMediaService.expire", expire),
    ):
        return await _expire_meeting_media_async(), expire, session


async def test_the_task_expires_and_commits_under_the_lock() -> None:
    count, expire, session = await _run(acquired=True)
    assert count == 3
    expire.assert_awaited_once()
    session.commit.assert_awaited_once()


async def test_the_task_skips_when_another_worker_holds_the_lock() -> None:
    count, expire, _session = await _run(acquired=False)
    assert count == 0
    expire.assert_not_awaited()


def test_unfinished_uploads_are_swept_after_a_day(tmp_path: Path) -> None:
    import os
    from datetime import UTC, datetime, timedelta

    from specivo.services.meeting_media_store import sweep_stale_parts

    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    stale = tmp_path / ".media-old.part"
    fresh = tmp_path / ".media-new.part"
    stored = tmp_path / "b1c2.mp3"
    for path in (stale, fresh, stored):
        path.write_bytes(b"x")
    two_days_ago = (now - timedelta(days=2)).timestamp()
    os.utime(stale, (two_days_ago, two_days_ago))
    os.utime(stored, (two_days_ago, two_days_ago))
    os.utime(fresh, (now.timestamp(), now.timestamp()))
    assert sweep_stale_parts(tmp_path, now - timedelta(days=1)) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [".media-new.part", "b1c2.mp3"]
    assert sweep_stale_parts(tmp_path / "missing", now) == 0


def test_unfinished_uploads_are_swept_hourly() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["sweep-stale-media-parts"]
    assert entry["task"] == "specivo.tasks.meetings.sweep_stale_media_parts"
    assert isinstance(entry["schedule"], crontab)
    assert entry["schedule"].hour == set(range(24))
    assert "specivo.tasks.meetings.sweep_stale_media_parts" in celery_app.tasks


def test_the_sweep_removes_parts_older_than_any_upload_may_run(tmp_path: Path) -> None:
    import os
    import time

    from specivo.services.meeting_media_pace import stale_part_age
    from specivo.tasks.meetings import sweep_stale_media_parts

    age = stale_part_age().total_seconds()
    now = time.time()
    stale = tmp_path / ".media-stale.part"
    running = tmp_path / ".media-running.part"
    for path, mtime in ((stale, now - age - 60), (running, now - age + 600)):
        path.write_bytes(b"x")
        os.utime(path, (mtime, mtime))
    with patch("specivo.services.attachment_service.AttachmentService.upload_dir", return_value=tmp_path):
        assert sweep_stale_media_parts() == 1
    assert [p.name for p in tmp_path.iterdir()] == [".media-running.part"]
