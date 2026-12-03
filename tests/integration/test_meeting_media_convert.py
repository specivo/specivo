"""Meeting media conversion end to end: upload, the audio-only copy made by the real ffmpeg, serving, purge, settings.

The Celery hops are run in the test, in order, with the code they call: the
upload queues ``(meeting, attachment)``; ``claim`` marks it converting for a
task id (``convert_meeting_media``); ``convert`` runs ffprobe and ffmpeg on it
as the media worker does, into ``MEDIA_OUTPUT_DIR/<task id>/``;
``finish_conversion`` takes the result and the file (``collect_meeting_media_conversion``).
The real worker logged in as the ``specivo-media`` ACL user is in
``test_media_worker_acl``. Media comes from the real ffmpeg
(``tests.fixtures.media_samples``); the tests skip without it.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import media_tools
from specivo.core.constants import MEETING_MEDIA_CONVERSION_SETTING
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service, meeting_media_convert, meeting_media_probe
from specivo.services.meeting_media_convert import claim, due_for_conversion, mark_pending, pending_conversions
from specivo.services.meeting_media_output import remove_output_dir
from specivo.services.meeting_media_service import MeetingMediaService
from specivo.tasks.media import convert
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures.media_samples import FFMPEG, FFPROBE, make, media_dir, needs_ffmpeg  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting, set_conversion

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SANDBOX = "sandbox; default-src 'none'; frame-ancestors 'none'"
CEILING = 600


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MCV")


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, Path]]:
    """Attachments and the output directory in a temporary directory, for the app and the media worker alike."""
    uploads, out = tmp_path / "attachments", tmp_path / "media-out"
    out.mkdir()
    monkeypatch.setattr(attachment_service, "_upload_dir", uploads)
    monkeypatch.setenv("MEDIA_INPUT_DIR", str(uploads / "meeting-media"))
    monkeypatch.setenv("MEDIA_OUTPUT_DIR", str(out))
    monkeypatch.setenv("MEDIA_ALLOW_UNISOLATED", "1")
    monkeypatch.setenv("FFMPEG_TIMEOUT_SECONDS", str(CEILING))
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    media_tools.reset_media_tools()
    yield uploads, out
    media_tools.reset_media_tools()


@pytest.fixture(autouse=True)
def no_broker(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[int, int]]]:
    """Conversions and probes queued after a commit are recorded here instead of going to the broker."""
    sent: list[list[tuple[int, int]]] = []
    monkeypatch.setattr(meeting_media_convert, "queue_conversions", lambda items: sent.append(list(items)) or 1)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return sent


async def _meeting(client: AsyncClient, world: World) -> int:
    return int((await create_meeting(client, world))["number"])


async def _upload(client: AsyncClient, world: World, number: int, path: Path, content_type: str) -> dict:
    content = await asyncio.to_thread(path.read_bytes)
    files = {"file": (path.name, content, content_type)}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    return resp.json()["media"]


async def _row(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    await db.refresh(meeting)
    return meeting


async def _media(client: AsyncClient, world: World, number: int, who: str = "member") -> dict:
    resp = await call(client, world, who, "GET", f"{world.base}{number}/")
    assert resp.status_code == 200, resp.text
    return resp.json()["media"]


async def _convert_now(db: AsyncSession, world: World, number: int, out: Path) -> dict:
    """Run the conversion's hops for the meeting's upload, as the workers would; the worker's result."""
    meeting = await _row(db, world, number)
    assert meeting.media_attachment_id is not None
    task_id = str(uuid.uuid4())
    name = await claim(db, meeting.id, meeting.media_attachment_id, task_id, utcnow(), ceiling_seconds=CEILING)
    assert name is not None
    await db.commit()
    result = await asyncio.to_thread(convert, name, task_id)
    outcome = await MeetingMediaService().finish_conversion(
        db, task_id, meeting.id, meeting.media_attachment_id, result, utcnow(), output_base=out
    )
    assert outcome.applied
    await db.commit()
    remove_output_dir(out, task_id)  # as collect_meeting_media_conversion does, whatever happened
    return result


def _streams(path: Path) -> list[dict]:
    assert FFPROBE is not None
    done = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return json.loads(done.stdout)["streams"]


async def _stored_path(db: AsyncSession, uploads: Path, attachment_id: int) -> Path:
    attachment = await db.get(Attachment, attachment_id)
    assert attachment is not None
    return uploads / attachment.disk_filename


async def _audit(db: AsyncSession, event: str, meeting_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == event, SecurityAuditLog.resource_id == meeting_id
    )
    return list((await db.execute(only_own_audit_rows(stmt.order_by(SecurityAuditLog.id)))).scalars())


async def _set_hours(client: AsyncClient, world: World, hours: int | None) -> None:
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        f"/api/v1/projects/{world.project.key}/",
        json={"meeting_media_original_retention_hours": hours},
    )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Converting
# ---------------------------------------------------------------------------


@needs_ffmpeg
async def test_an_mp3_is_converted_and_only_the_opus_copy_is_played(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    no_broker: list[list[tuple[int, int]]],
) -> None:
    uploads, out = dirs
    number = await _meeting(client, world)
    uploaded = await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    # Processing: nothing plays yet, and the upload is not offered to readers.
    assert uploaded["conversion_status"] == "pending"
    assert uploaded["url"] is None and uploaded["attachment_id"] is None
    meeting = await _row(db_session, world, number)
    queued = pending_conversions(db_session) + [item for batch in no_broker for item in batch]
    assert (meeting.id, meeting.media_attachment_id) in queued
    member_view = await _media(client, world, number)
    assert member_view["url"] is None and member_view["original"] is None
    upload_url = f"/api/v1/attachments/{meeting.media_attachment_id}/download/"
    assert (await call(client, world, "member", "GET", upload_url)).status_code == 404

    version = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()["lock_version"]
    result = await _convert_now(db_session, world, number, out)
    assert result["status"] == "ok"
    assert list(out.iterdir()) == []  # the output was taken, nothing is left behind
    # Background work never moves the meeting's lock_version: a client's next edit is no conflict.
    assert (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()["lock_version"] == version

    media = await _media(client, world, number)
    assert media["conversion_status"] == "ready" and media["converted_at"]
    assert media["content_type"] == "audio/ogg" and media["filename"] == "tone.ogg"
    assert media["playable"] == "yes"
    played = await call(client, world, "member", "GET", media["url"])
    assert played.status_code == 200
    assert played.headers["content-type"] == "audio/ogg"
    assert played.headers["content-disposition"].startswith("inline;")
    assert played.headers.get_list("content-security-policy") == [SANDBOX]
    assert played.headers["cross-origin-resource-policy"] == "same-origin"
    assert played.headers["x-content-type-options"] == "nosniff"
    part = await client.get(
        media["url"], headers={"Range": "bytes=0-3", "Authorization": f"Bearer {world.keys['member']}"}
    )
    assert part.status_code == 206 and part.content == b"OggS"

    stored = await _stored_path(db_session, uploads, media["attachment_id"])
    assert stored.parent == uploads / "meeting-media" and stored.suffix == ".ogg"
    streams = _streams(stored)
    assert [(s["codec_type"], s["codec_name"]) for s in streams] == [("audio", "opus")]
    rows = await _audit(db_session, "meeting_media_converted", meeting.id)
    assert len(rows) == 1 and rows[0].user_id is None and rows[0].details["content_type"] == "audio/ogg"


@needs_ffmpeg
async def test_an_h264_aac_video_keeps_only_its_sound(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    uploads, out = dirs
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "h264"), "video/mp4")
    await _convert_now(db_session, world, number, out)
    media = await _media(client, world, number)
    assert media["conversion_status"] == "ready" and media["content_type"] == "audio/ogg"
    streams = _streams(await _stored_path(db_session, uploads, media["attachment_id"]))
    assert [s["codec_type"] for s in streams] == ["audio"]
    assert streams[0]["codec_name"] == "opus"


@needs_ffmpeg
async def test_a_video_without_sound_fails_as_no_audio_track_and_keeps_the_upload(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
) -> None:
    uploads, out = dirs
    assert FFMPEG is not None
    silent = uploads.parent / "silent.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=1", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", str(silent)],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    number = await _meeting(client, world)
    await _upload(client, world, number, silent, "video/mp4")
    result = await _convert_now(db_session, world, number, out)
    assert result == {"status": "failed", "error": "no_audio_track"}
    assert list(out.iterdir()) == []

    media = await _media(client, world, number)
    assert media["conversion_status"] == "failed" and media["conversion_error"] == "no_audio_track"
    assert media["url"] is None  # a failed conversion plays nothing
    meeting = await _row(db_session, world, number)
    assert meeting.media_attachment_id is not None and meeting.media_original_purged_at is None
    # Admins see why, and the upload.
    admin_view = await _media(client, world, number, "manager")
    assert admin_view["original"]["attachment_id"] == meeting.media_attachment_id
    assert admin_view["original"]["purge_at"] is None
    # No purge for a failed conversion.
    assert await MeetingMediaService().purge_originals(db_session, utcnow() + timedelta(days=3650)) == 0


@needs_ffmpeg
@pytest.mark.parametrize(
    ("sample", "cut", "content_type"),
    [("mp3", "garbage", "audio/mpeg"), ("h264", "truncated", "video/mp4")],
    ids=["mp3-garbage", "mp4-truncated"],
)
async def test_a_corrupt_file_fails_and_can_be_retried(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    no_broker: list[list[tuple[int, int]]],
    sample: str,
    cut: str,
    content_type: str,
) -> None:
    _uploads, out = dirs
    content = await asyncio.to_thread(make(media_dir, sample).read_bytes)
    # A real header (so the upload is accepted), then garbage or nothing.
    broken = content[:600] + bytes(range(256)) * 40 if cut == "garbage" else content[:400]
    path = out.parent / f"broken-{sample}"
    await asyncio.to_thread(path.write_bytes, broken)
    number = await _meeting(client, world)
    await _upload(client, world, number, path, content_type)
    await _convert_now(db_session, world, number, out)
    assert list(out.iterdir()) == []
    media = await _media(client, world, number)
    if cut == "garbage" and media["conversion_status"] == "ready":
        # The MP3 decoder resyncs past garbage: what it decoded was re-encoded and passed every check.
        assert media["content_type"] == "audio/ogg"
        return
    # ffmpeg refuses it, or decodes a few good frames and the main side refuses the short copy.
    assert media["conversion_status"] == "failed", media
    assert media["conversion_error"].startswith(("probe_", "ffmpeg_failed", "no_audio_track", "duration_mismatch"))
    assert media["url"] is None
    # No copy was stored, and no checked copy was left behind.
    assert not any(p.suffix == ".ogg" for p in (_uploads / "meeting-media").iterdir())
    assert list(_uploads.glob(".media-*.part")) == []

    # Retry: manage_meetings; starts again from nothing.
    retry_url = f"{world.base}{number}/media/conversion/"
    assert (await call(client, world, "member", "POST", retry_url)).status_code == 403
    no_broker.clear()
    again = await call(client, world, "author", "POST", retry_url)
    assert again.status_code == 200, again.text
    assert again.json()["media"]["conversion_status"] == "pending"
    meeting = await _row(db_session, world, number)
    assert meeting.media_conversion["attempts"] == 1 and meeting.media_conversion["queued_at"]  # attempts still count
    # While it waits, no second retry.
    busy = await call(client, world, "author", "POST", retry_url)
    assert busy.status_code == 409 and busy.json()["errors"][0]["code"] == "media_conversion_running"


async def test_a_stale_or_forged_result_is_ignored(
    client: AsyncClient, world: World, dirs: tuple[Path, Path], db_session: AsyncSession
) -> None:
    from tests.fixtures import meeting_media as tiny

    _uploads, out = dirs
    number = await _meeting(client, world)
    files = {"file": ("call.mp3", tiny.mp3(), "audio/mpeg")}
    assert (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).status_code == 201
    meeting = await _row(db_session, world, number)
    assert meeting.media_attachment_id is not None
    task_id = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, meeting.media_attachment_id, task_id, utcnow(), ceiling_seconds=CEILING)
    await db_session.commit()
    service = MeetingMediaService()
    ok = {"status": "ok", "output": "audio.ogg", "output_bytes": 100, "duration_ms": 1000}
    # Another task's result does not apply.
    other = await service.finish_conversion(
        db_session, str(uuid.uuid4()), meeting.id, meeting.media_attachment_id, ok, utcnow(), output_base=out
    )
    assert not other.applied
    # A result that says ok without a file: refused by the main side's check.
    told = await service.finish_conversion(
        db_session, task_id, meeting.id, meeting.media_attachment_id, ok, utcnow(), output_base=out
    )
    await db_session.commit()
    assert told.applied and not told.stored
    meeting = await _row(db_session, world, number)
    assert meeting.media_conversion_status == "failed"
    assert meeting.media_conversion["error"] == "output_missing"
    # A result outside the schema is invalid.
    task_id = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, meeting.media_attachment_id, task_id, utcnow(), ceiling_seconds=CEILING)
    forged = await service.finish_conversion(
        db_session, task_id, meeting.id, meeting.media_attachment_id, {"status": "ok", "output": "../x"}, utcnow(),
        output_base=out,
    )  # fmt: skip
    await db_session.commit()
    assert forged.applied and not forged.stored
    assert (await _row(db_session, world, number)).media_conversion["error"] == "invalid_result"


# ---------------------------------------------------------------------------
# The original: admin-only, then purged
# ---------------------------------------------------------------------------


@needs_ffmpeg
async def test_the_original_is_for_administrators_only_until_it_is_purged(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    uploads, out = dirs
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    await _convert_now(db_session, world, number, out)
    meeting = await _row(db_session, world, number)
    original_id = meeting.media_attachment_id
    assert original_id is not None
    url = f"/api/v1/attachments/{original_id}/download/"

    # Readers (and an editor who is not a project admin) see no original and get 404 for it.
    for who in ("member", "author"):
        assert (await _media(client, world, number, who))["original"] is None
        assert (await call(client, world, who, "GET", url)).status_code == 404
        assert (await call(client, world, who, "GET", f"/api/v1/attachments/{original_id}/")).status_code == 404
    # Project and instance administrators get it, as a download in the sandbox, never inline.
    for who in ("manager", "admin"):
        view = await _media(client, world, number, who)
        assert view["original"]["attachment_id"] == original_id
        assert view["original"]["purge_at"] is not None
        got = await call(client, world, who, "GET", url)
        assert got.status_code == 200
        assert got.headers["content-disposition"].startswith("attachment;")
        assert got.headers["content-type"] == "audio/mpeg"
        assert got.headers.get_list("content-security-policy") == [SANDBOX]
        assert got.headers["x-content-type-options"] == "nosniff"
    # An agent acting for a reader does not get it either.
    assert (await call(client, world, "agent", "GET", url)).status_code == 404

    stored = await _stored_path(db_session, uploads, original_id)
    assert stored.exists()


@needs_ffmpeg
async def test_the_purge_runs_at_the_delay_exactly_and_once(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads, out = dirs
    await _set_hours(client, world, 2)
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    await _convert_now(db_session, world, number, out)
    meeting = await _row(db_session, world, number)
    converted_at = meeting.media_converted_at
    assert converted_at is not None
    original_id, audio_id = meeting.media_attachment_id, meeting.media_audio_attachment_id
    assert original_id is not None and audio_id is not None
    original_file = await _stored_path(db_session, uploads, original_id)
    service = MeetingMediaService()

    assert await service.purge_originals(db_session, converted_at + timedelta(hours=2, seconds=-1)) == 0
    # With conversion off, nothing is purged, however late.
    set_conversion(monkeypatch, "off")
    assert await service.purge_originals(db_session, converted_at + timedelta(days=30)) == 0
    set_conversion(monkeypatch, "audio")
    await db_session.commit()
    assert (await _row(db_session, world, number)).media_attachment_id == original_id

    version = meeting.lock_version
    assert await service.purge_originals(db_session, converted_at + timedelta(hours=2)) == 1
    await db_session.commit()
    meeting = await _row(db_session, world, number)
    assert meeting.lock_version == version
    assert meeting.media_attachment_id is None and meeting.media_audio_attachment_id == audio_id
    assert meeting.media_original_purged_at == converted_at + timedelta(hours=2)
    assert not original_file.exists()
    assert await db_session.get(Attachment, original_id) is None
    rows = await _audit(db_session, "meeting_media_original_purged", meeting.id)
    assert len(rows) == 1 and rows[0].user_id is None and rows[0].details["retention_hours"] == 2

    # Idempotent: nothing more, the copy still plays, the response says the upload is gone.
    assert await service.purge_originals(db_session, converted_at + timedelta(days=30)) == 0
    media = await _media(client, world, number, "manager")
    assert media["original"] is None and media["original_purged_at"]
    assert (await call(client, world, "member", "GET", media["url"])).status_code == 200


@needs_ffmpeg
async def test_the_instance_default_applies_without_a_project_delay_and_zero_purges_at_once(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    _uploads, out = dirs
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    await _convert_now(db_session, world, number, out)
    meeting = await _row(db_session, world, number)
    converted_at = meeting.media_converted_at
    assert converted_at is not None
    service = MeetingMediaService()
    # The instance default, 24 h.
    assert await service.purge_originals(db_session, converted_at + timedelta(hours=23, minutes=59)) == 0
    assert await service.purge_originals(db_session, converted_at + timedelta(hours=24)) == 1
    await db_session.commit()

    # A project delay of 0 purges right after the conversion, in the same step.
    await _set_hours(client, world, 0)
    project = (await call(client, world, "manager", "GET", f"/api/v1/projects/{world.project.key}/")).json()
    assert project["meeting_media_original_retention_hours"] == 0
    second = await _meeting(client, world)
    await _upload(client, world, second, make(media_dir, "mp3"), "audio/mpeg")
    await _convert_now(db_session, world, second, out)
    meeting = await _row(db_session, world, second)
    assert meeting.media_attachment_id is None and meeting.media_original_purged_at is not None
    assert meeting.media_conversion_status == "ready"
    # Null goes back to the instance default.
    await _set_hours(client, world, None)
    project = (await call(client, world, "manager", "GET", f"/api/v1/projects/{world.project.key}/")).json()
    assert project["meeting_media_original_retention_hours"] is None
    # Only a project administrator sets it.
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"/api/v1/projects/{world.project.key}/",
        json={"meeting_media_original_retention_hours": 1},
    )
    assert resp.status_code in (403, 404)


@needs_ffmpeg
async def test_media_retention_still_deletes_everything(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    uploads, out = dirs
    held = utcnow() - timedelta(days=10)
    created = await create_meeting(client, world, starts_at=held.replace(tzinfo=None).isoformat(), timezone="UTC")
    number = int(created["number"])
    await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    await _convert_now(db_session, world, number, out)
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        f"/api/v1/projects/{world.project.key}/",
        json={"meeting_media_retention_days": 5},
    )
    assert resp.status_code == 200
    assert await MeetingMediaService().expire(db_session, utcnow()) == 1
    await db_session.commit()
    meeting = await _row(db_session, world, number)
    assert meeting.media_attachment_id is None and meeting.media_audio_attachment_id is None
    assert meeting.media_conversion_status is None and meeting.media_deleted_at is not None
    assert sorted(p for p in (uploads / "meeting-media").iterdir()) == []


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


async def test_with_conversion_off_the_upload_plays_with_every_hardened_header(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures import meeting_media as tiny

    set_conversion(monkeypatch, "off")
    number = await _meeting(client, world)
    files = {"file": ("call.mp3", tiny.mp3(), "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201
    media = resp.json()["media"]
    assert media["conversion_status"] is None and media["url"]
    assert pending_conversions(db_session) == []
    for headers, status in (({}, 200), ({"Range": "bytes=0-9"}, 206)):
        got = await client.get(media["url"], headers={**headers, "Authorization": f"Bearer {world.keys['member']}"})
        assert got.status_code == status
        assert got.headers["content-type"] == "audio/mpeg"
        assert got.headers["content-disposition"].startswith("inline;")
        assert got.headers["x-content-type-options"] == "nosniff"
        assert got.headers.get_list("content-security-policy") == [SANDBOX]
        assert got.headers["cross-origin-resource-policy"] == "same-origin"
    # Nothing is due for conversion while off.
    assert pending_conversions(db_session) == []


async def test_switching_off_plays_what_waits_and_stops_the_purge_switching_on_backfills(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures import meeting_media as tiny

    number = await _meeting(client, world)
    files = {"file": ("call.mp3", tiny.mp3(), "audio/mpeg")}
    assert (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).status_code == 201
    assert (await _media(client, world, number))["url"] is None  # pending

    set_conversion(monkeypatch, "off")
    assert (await _media(client, world, number))["url"] is not None  # off: the upload plays

    # An upload made while off has no status; switching on makes it due for the sweep (backfill).
    later = await _meeting(client, world)
    assert (await call(client, world, "author", "POST", f"{world.base}{later}/media/", files=files)).status_code == 201
    row = await _row(db_session, world, later)
    assert row.media_conversion_status is None
    set_conversion(monkeypatch, "audio")
    soon = utcnow() + timedelta(minutes=20)
    due = await due_for_conversion(db_session, soon, 50, ceiling_seconds=CEILING, converter_ready=True)
    assert (row.id, row.media_attachment_id) in due
    # Without a converter the backfill waits.
    idle = await due_for_conversion(db_session, soon, 50, ceiling_seconds=CEILING, converter_ready=False)
    assert (row.id, row.media_attachment_id) not in idle
    await mark_pending(db_session, due, utcnow())
    await db_session.commit()
    assert (await _row(db_session, world, later)).media_conversion_status == "pending"


async def test_without_a_converter_nothing_plays_admins_get_the_original_and_the_reason_is_shown(
    client: AsyncClient,
    world: World,
    dirs: tuple[Path, Path],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.services.meeting_media_convert import mark_unavailable
    from tests.fixtures import meeting_media as tiny

    number = await _meeting(client, world)
    files = {"file": ("call.mp3", tiny.mp3(), "audio/mpeg")}
    assert (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).status_code == 201
    meeting = await _row(db_session, world, number)
    assert meeting.media_attachment_id is not None
    assert await mark_unavailable(db_session, meeting.id, meeting.media_attachment_id, "ffmpeg_not_found", utcnow())
    await db_session.commit()
    # Conversion on, ffmpeg missing: nothing plays, the reason is shown.
    media = await _media(client, world, number)
    assert media["conversion_status"] == "unavailable" and media["conversion_error"] == "ffmpeg_not_found"
    assert media["url"] is None and media["original"] is None
    url = f"/api/v1/attachments/{meeting.media_attachment_id}/download/"
    assert (await call(client, world, "member", "GET", url)).status_code == 404
    # An administrator downloads the original, never inline.
    admin_view = await _media(client, world, number, "manager")
    assert admin_view["original"]["attachment_id"] == meeting.media_attachment_id
    got = await call(client, world, "manager", "GET", url)
    assert got.status_code == 200 and got.headers["content-disposition"].startswith("attachment;")
    # Only turning conversion off plays the upload.
    set_conversion(monkeypatch, "off")
    played = await _media(client, world, number)
    assert played["url"] == url
    assert (await call(client, world, "member", "GET", url)).headers["content-disposition"].startswith("inline;")


async def test_only_an_instance_admin_changes_the_setting_and_every_change_is_audited(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    url = "/api/v1/admin/settings/meeting-media/"
    assert (await call(client, world, "manager", "GET", url)).status_code == 403
    assert (await call(client, world, "manager", "PATCH", url, json={"conversion": "off"})).status_code == 403
    got = await call(client, world, "admin", "GET", url)
    assert got.status_code == 200
    assert got.json()["conversion"] == "audio" and got.json()["original_retention_hours"] == 24
    assert got.json()["status"] in ("converting", "unavailable")

    changed = await call(
        client, world, "admin", "PATCH", url, json={"conversion": "off", "original_retention_hours": 6}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["conversion"] == "off" and changed.json()["status"] == "off"
    rows = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(SecurityAuditLog.event_type == "meeting_media_settings_changed")
                )
            )
        ).scalars()
    )
    assert len(rows) == 1 and rows[0].user_id == world.user("admin").id
    assert rows[0].details["changes"] == {
        "conversion": {"old": "audio", "new": "off"},
        "original_retention_hours": {"old": 24, "new": 6},
    }
    # The same values again: nothing is written.
    assert (await call(client, world, "admin", "PATCH", url, json={"conversion": "off"})).status_code == 200
    assert (await call(client, world, "admin", "PATCH", url, json={"original_retention_hours": -1})).status_code == 422
    assert (await call(client, world, "admin", "PATCH", url, json={"conversion": "video"})).status_code == 422
    # The generic settings route refuses the keys.
    generic = await call(
        client, world, "admin", "PATCH", "/api/v1/admin/settings/", json={MEETING_MEDIA_CONVERSION_SETTING: "off"}
    )
    assert generic.status_code == 422 and generic.json()["errors"][0]["code"] == "setting_managed_elsewhere"


async def test_the_admin_settings_card_explains_the_risks_and_saves(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    page = await admin_client.get("/admin/settings/")
    assert page.status_code == 200
    text = page.text
    assert 'id="meeting-media"' in text
    assert "media decoder" in text and "personal metadata" in text and "do not protect the decoder" in text
    assert "only the audio remains" in text
    form = {"cookies": {"access_token": admin_client.state.token}, "follow_redirects": False}
    saved = await admin_client.post(
        "/admin/settings/meeting-media/", data={"conversion": "off", "original_retention_hours": "48"}, **form
    )
    assert saved.status_code == 303 and "media=saved" in saved.headers["location"]
    bad = await admin_client.post(
        "/admin/settings/meeting-media/", data={"conversion": "off", "original_retention_hours": "soon"}, **form
    )
    assert bad.headers["location"].endswith("?media=invalid_hours#meeting-media-result")
    wrong = await admin_client.post(
        "/admin/settings/meeting-media/", data={"conversion": "video", "original_retention_hours": "1"}, **form
    )
    assert "media=invalid_conversion" in wrong.headers["location"]
    shown = await admin_client.get("/admin/settings/?media=invalid_hours")
    assert 'id="meeting-media-result"' in shown.text and 'aria-invalid="true"' in shown.text
    page = await admin_client.get("/admin/settings/?media=saved")
    assert "Conversion is off." in page.text and 'value="48"' in page.text


# ---------------------------------------------------------------------------
# Claims, retries and the sweep
# ---------------------------------------------------------------------------


async def _tiny(client: AsyncClient, world: World, db: AsyncSession) -> Meeting:
    from tests.fixtures import meeting_media as tiny

    number = await _meeting(client, world)
    files = {"file": ("call.mp3", tiny.mp3(), "audio/mpeg")}
    assert (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).status_code == 201
    meeting = await _row(db, world, number)
    assert meeting.media_attachment_id is not None
    return meeting


async def test_a_running_conversion_is_not_claimed_twice_until_it_is_lost(
    client: AsyncClient, world: World, dirs: tuple[Path, Path], db_session: AsyncSession
) -> None:
    meeting = await _tiny(client, world, db_session)
    aid = meeting.media_attachment_id
    assert aid is not None
    now = utcnow()
    first = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, aid, first, now, ceiling_seconds=CEILING)
    # A duplicate message while it runs: refused, the first task keeps the claim.
    assert await claim(db_session, meeting.id, aid, str(uuid.uuid4()), now, ceiling_seconds=CEILING) is None
    lost = now + meeting_media_convert.lost_converting_after(CEILING) + timedelta(seconds=1)
    second = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, aid, second, lost, ceiling_seconds=CEILING)
    await db_session.commit()
    row = await _row(db_session, world, int(meeting.number))
    assert row.media_conversion["task"] == second and row.media_conversion["attempts"] == 2


async def test_a_retryable_failure_is_queued_again_later_and_a_final_one_is_not(
    client: AsyncClient, world: World, dirs: tuple[Path, Path], db_session: AsyncSession
) -> None:
    _uploads, out = dirs
    meeting = await _tiny(client, world, db_session)
    aid = meeting.media_attachment_id
    assert aid is not None
    task_id = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, aid, task_id, utcnow(), ceiling_seconds=CEILING)
    ok = {"status": "ok", "output": "audio.ogg", "output_bytes": 100}
    await MeetingMediaService().finish_conversion(db_session, task_id, meeting.id, aid, ok, utcnow(), output_base=out)
    await db_session.commit()  # the output was lost (a restarted tmpfs): output_missing, which may pass
    later = utcnow() + meeting_media_convert.RETRY_FAILED_AFTER + timedelta(minutes=1)
    due = await due_for_conversion(db_session, later, 50, ceiling_seconds=CEILING, converter_ready=True)
    assert (meeting.id, aid) in due
    assert await due_for_conversion(db_session, utcnow(), 50, ceiling_seconds=CEILING, converter_ready=True) == []

    # A worker that says "unavailable" is not believed: a failure that may pass, never a played upload.
    task_id = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, aid, task_id, utcnow(), ceiling_seconds=CEILING)
    told = {"status": "unavailable", "error": "ffmpeg_not_found"}
    await MeetingMediaService().finish_conversion(db_session, task_id, meeting.id, aid, told, utcnow(), output_base=out)
    await db_session.commit()
    assert (await _row(db_session, world, int(meeting.number))).media_conversion_status == "failed"
    assert (await _media(client, world, int(meeting.number)))["url"] is None

    # no_audio_track is final.
    task_id = str(uuid.uuid4())
    assert await claim(db_session, meeting.id, aid, task_id, utcnow(), ceiling_seconds=CEILING)
    final = {"status": "failed", "error": "no_audio_track"}
    await MeetingMediaService().finish_conversion(
        db_session, task_id, meeting.id, aid, final, utcnow(), output_base=out
    )
    await db_session.commit()
    assert await due_for_conversion(db_session, later, 50, ceiling_seconds=CEILING, converter_ready=True) == []


async def test_attempts_are_capped_and_given_up(
    client: AsyncClient, world: World, dirs: tuple[Path, Path], db_session: AsyncSession
) -> None:
    meeting = await _tiny(client, world, db_session)
    aid = meeting.media_attachment_id
    assert aid is not None
    now = utcnow()
    for _ in range(meeting_media_convert.MAX_ATTEMPTS):
        lost = now + meeting_media_convert.lost_converting_after(CEILING) + timedelta(seconds=1)
        assert await claim(db_session, meeting.id, aid, str(uuid.uuid4()), now, ceiling_seconds=CEILING)
        now = lost
    assert await meeting_media_convert.give_up(db_session, now, CEILING) == 1
    await db_session.commit()
    row = await _row(db_session, world, int(meeting.number))
    assert row.media_conversion_status == "failed" and row.media_conversion["error"] == "gave_up"
    # A retry by hand still works, up to its own cap.
    retry_url = f"{world.base}{meeting.number}/media/conversion/"
    assert (await call(client, world, "author", "POST", retry_url)).status_code == 200
    row = await _row(db_session, world, int(meeting.number))
    row.media_conversion = {"attempts": meeting_media_convert.MAX_ATTEMPTS_BY_HAND, "error": "timeout"}
    row.media_conversion_status = "failed"
    await db_session.commit()
    refused = await call(client, world, "author", "POST", retry_url)
    assert refused.status_code == 409
    assert refused.json()["errors"][0]["code"] == "media_conversion_attempts_exhausted"


async def test_a_recording_outside_the_media_directory_is_never_converted(
    client: AsyncClient, world: World, dirs: tuple[Path, Path], db_session: AsyncSession
) -> None:
    meeting = await _tiny(client, world, db_session)
    aid = meeting.media_attachment_id
    assert aid is not None
    attachment = await db_session.get(Attachment, aid)
    assert attachment is not None
    attachment.disk_filename = attachment.disk_filename.removeprefix("meeting-media/")  # stored before 0.18
    row = await _row(db_session, world, int(meeting.number))
    row.media_conversion_status = None
    await db_session.commit()
    later = utcnow() + timedelta(hours=1)
    assert await due_for_conversion(db_session, later, 50, ceiling_seconds=CEILING, converter_ready=True) == []
    # Queued anyway (a retry): unavailable, and the upload plays as before.
    await meeting_media_convert.mark_pending(db_session, [(meeting.id, aid)], utcnow())
    assert await claim(db_session, meeting.id, aid, str(uuid.uuid4()), utcnow(), ceiling_seconds=CEILING) is None
    await db_session.commit()
    media = await _media(client, world, int(meeting.number))
    assert media["conversion_status"] == "unavailable" and media["conversion_error"] == "outside_media_dir"
    assert media["url"] is None


async def test_a_tools_report_the_media_worker_bloated_is_ignored() -> None:
    from specivo.services.media_tools_status import MAX_REPORT_BYTES, parse_report

    good = json.dumps({"ffprobe": {"found": True}, "ffmpeg": {"found": True, "version": "7.1"}})
    assert parse_report(good) is not None and parse_report(good).ffmpeg_found  # type: ignore[union-attr]
    assert parse_report(good + " " * MAX_REPORT_BYTES) is None
    assert parse_report("[" * 1500 + "]" * 1500) is None
