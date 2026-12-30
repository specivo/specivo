"""A meeting recording's technical metadata end to end: upload, the probe with the real ffprobe, the meeting response.

The Celery hops are run in the test, in order, with the services they call:
the upload queues ``(meeting, attachment)``; ``claim`` counts the attempt and
gives the recording's name (``probe_meeting_media``); ``probe`` runs ffprobe
on it, as the media worker does; ``apply_result`` stores what came back
(``collect_meeting_media_probe``). The real worker, Valkey ACL user and
result hand-over are in ``test_media_worker_acl``. Media comes from the real ffmpeg
(``tests.fixtures.media_samples``); the tests skip without it, except the
ones about a missing ffprobe.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import media_tools
from specivo.core.media_tools import TOOLS_REPORT_KEY
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.schemas.media_probe import ProbeResult
from specivo.services import attachment_service, meeting_media_probe
from specivo.services.meeting_media_probe import (
    MAX_ATTEMPTS,
    apply_result,
    claim,
    due_for_probe,
    give_up,
    pending_probes,
)
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.tasks.media import probe
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures.media_samples import encoder_available, make, media_dir, needs_ffmpeg  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MPR")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Attachments in a temporary directory, for the app and for the media worker's settings alike."""
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setenv("MEDIA_INPUT_DIR", str(target / "meeting-media"))
    monkeypatch.setenv("MEDIA_ALLOW_UNISOLATED", "1")
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    media_tools.reset_media_tools()
    yield target
    media_tools.reset_media_tools()


@pytest.fixture(autouse=True)
def no_broker(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[int, int]]]:
    """Probes queued after a commit are recorded here instead of going to the broker."""
    sent: list[list[tuple[int, int]]] = []
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: sent.append(list(items)) or len(items))
    return sent


async def _meeting(client: AsyncClient, world: World) -> int:
    return int((await create_meeting(client, world))["number"])


async def _upload(
    client: AsyncClient, world: World, number: int, path: Path, content_type: str, name: str = ""
) -> dict:
    content = await asyncio.to_thread(path.read_bytes)
    files = {"file": (name or path.name, content, content_type)}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _row(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    await db.refresh(meeting)
    return meeting


async def _claim(db: AsyncSession, world: World, number: int) -> tuple[Meeting, str]:
    meeting = await _row(db, world, number)
    assert meeting.media_attachment_id is not None
    name = await claim(db, meeting.id, meeting.media_attachment_id, utcnow())
    assert name is not None
    return meeting, name


async def _probe_now(db: AsyncSession, world: World, number: int) -> ProbeResult | None:
    """Run the probe's hops for the meeting's current recording, as the workers would."""
    meeting, name = await _claim(db, world, number)
    assert meeting.media_attachment_id is not None
    return await apply_result(db, meeting.id, meeting.media_attachment_id, probe(name), utcnow())


async def _media(client: AsyncClient, world: World, number: int) -> dict:
    resp = await call(client, world, "member", "GET", f"{world.base}{number}/")
    assert resp.status_code == 200, resp.text
    return resp.json()["media"]


# ---------------------------------------------------------------------------
# Probing after an upload
# ---------------------------------------------------------------------------


@needs_ffmpeg
async def test_an_uploaded_mp3_is_probed(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    no_broker: list[list[tuple[int, int]]],
) -> None:
    number = await _meeting(client, world)
    uploaded = (await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg"))["media"]
    assert uploaded["probe_status"] == "pending"
    assert uploaded["playable"] == "unknown" and uploaded["duration_ms"] is None

    meeting = await _row(db_session, world, number)
    # Queued on the transaction, or already handed over if the request's commit was a real one.
    queued = pending_probes(db_session) + [item for batch in no_broker for item in batch]
    assert (meeting.id, uploaded["attachment_id"]) in queued

    assert await _probe_now(db_session, world, number)
    media = await _media(client, world, number)
    assert media["probe_status"] == "ok"
    assert abs(media["duration_ms"] - 2000) <= 50
    assert [(s["type"], s["codec"]) for s in media["probe"]["streams"]] == [("audio", "mp3")]
    assert media["playable"] == "yes" and media["unplayable_reason"] is None
    assert media["probe"]["ffprobe_version"]
    # The raw ffprobe dump is not stored.
    assert set(meeting.media_probe or {}) <= set(media["probe"])


@needs_ffmpeg
async def test_hevc_is_not_playable_and_h264_is(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    h264 = await _meeting(client, world)
    await _upload(client, world, h264, make(media_dir, "h264"), "video/mp4")
    await _probe_now(db_session, world, h264)
    assert (await _media(client, world, h264))["playable"] == "yes"

    if not encoder_available("libx265"):
        pytest.skip("this ffmpeg has no HEVC encoder (libx265)")
    hevc = await _meeting(client, world)
    await _upload(client, world, hevc, make(media_dir, "hevc"), "video/mp4")
    await _probe_now(db_session, world, hevc)
    media = await _media(client, world, hevc)
    assert media["playable"] == "no"
    assert media["unplayable_reason"] == "HEVC video in MP4 is not playable in most browsers."


@needs_ffmpeg
async def test_a_file_named_mp3_holding_ogg_is_probed_as_ogg(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "opus"), "audio/mpeg", name="x.mp3")
    await _probe_now(db_session, world, number)
    media = await _media(client, world, number)
    assert media["content_type"] == "audio/ogg"
    assert [s["codec"] for s in media["probe"]["streams"]] == ["opus"]
    assert media["probe"]["container"] == "ogg"


async def test_without_ffprobe_the_upload_works_and_the_status_is_unavailable(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fixtures import meeting_media as tiny

    monkeypatch.setenv("FFPROBE_PATH", str(upload_dir / "missing" / "ffprobe"))
    media_tools.reset_media_tools()
    number = await _meeting(client, world)
    files = {"file": ("call.wav", tiny.wav(), "audio/wav")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text

    await _probe_now(db_session, world, number)
    media = await _media(client, world, number)
    assert media["probe_status"] == "unavailable"
    assert media["probe_error"] == "ffprobe_not_found"
    assert media["playable"] == "unknown"
    played = await call(client, world, "member", "GET", media["url"])
    assert played.status_code == 200 and played.content == tiny.wav()


async def _rejected_rows(db: AsyncSession, meeting_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == AuditEvent.MEETING_MEDIA_REJECTED, SecurityAuditLog.resource_id == meeting_id
    )
    return list((await db.execute(only_own_audit_rows(stmt))).scalars())


async def _assert_discarded(
    client: AsyncClient,
    world: World,
    db: AsyncSession,
    number: int,
    upload_dir: Path,
    media: dict,
    reason: str,
    main_side: str,
) -> None:
    """The upload is gone (row, file, response), the meeting says why, and one audit row holds ids and the reason."""
    await db.commit()
    meeting = await _row(db, world, number)
    got = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    assert got["media"] is None
    assert got["media_rejected"] is True and got["media_rejected_reason"] == reason
    assert got["media_deleted_at"] is not None and got["media_deleted_by"] is None
    assert meeting.media_attachment_id is None
    assert list((upload_dir / "meeting-media").iterdir()) == []
    for url in (media["url"], media["download_url"]):
        assert (await call(client, world, "member", "GET", url)).status_code == 404
    rows = await _rejected_rows(db, meeting.id)
    assert len(rows) == 1
    assert rows[0].user_id is None and rows[0].project_id == world.project.id
    assert rows[0].details == {
        "number": number,
        "attachment_id": media["attachment_id"],
        "reason": reason,
        "main_side": main_side,
    }


@needs_ffmpeg
async def test_a_truncated_video_is_discarded_and_the_meeting_says_why(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    whole = make(media_dir, "h264").read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole[: len(whole) // 2])
    number = await _meeting(client, world)
    media = (await _upload(client, world, number, cut, "video/mp4"))["media"]
    meeting = await _row(db_session, world, number)
    version = meeting.lock_version
    stored = await _probe_now(db_session, world, number)
    assert stored is not None and stored.error == "unreadable"
    await _assert_discarded(client, world, db_session, number, upload_dir, media, "unreadable", "disagree")
    # A background verdict: the meeting's version does not move.
    assert (await _row(db_session, world, number)).lock_version == version


@needs_ffmpeg
async def test_a_text_file_that_passes_the_mp3_check_is_discarded(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, tmp_path: Path
) -> None:
    # An ID3 tag is enough for the upload's type check; ffprobe finds no MPEG audio after it.
    fake = tmp_path / "notes.mp3"
    fake.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x0a" + b"\x00" * 10 + b"Minutes of the weekly sync.\n" * 400)
    number = await _meeting(client, world)
    uploaded = (await _upload(client, world, number, fake, "audio/mpeg"))["media"]
    assert uploaded["content_type"] == "audio/mpeg"
    stored = await _probe_now(db_session, world, number)
    assert stored is not None and stored.error in ("unreadable", "no_media_streams")
    await _assert_discarded(client, world, db_session, number, upload_dir, uploaded, str(stored.error), "disagree")


@needs_ffmpeg
async def test_a_video_without_sound_is_discarded(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    number = await _meeting(client, world)
    media = (await _upload(client, world, number, make(media_dir, "silent"), "video/mp4"))["media"]
    stored = await _probe_now(db_session, world, number)
    assert stored is not None and stored.error == "no_audio_stream"
    await _assert_discarded(client, world, db_session, number, upload_dir, media, "no_audio_stream", "disagree")


@needs_ffmpeg
async def test_a_valid_mp4_plays_the_original_with_every_hardened_header(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    sample = make(media_dir, "h264")
    number = await _meeting(client, world)
    await _upload(client, world, number, sample, "video/mp4")
    await _probe_now(db_session, world, number)
    await db_session.commit()
    got = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert got["media_rejected"] is False and got["media_rejected_reason"] is None
    media = got["media"]
    assert media["probe_status"] == "ok" and media["playable"] == "yes"
    for headers, status in (({}, 200), ({"Range": "bytes=0-9"}, 206)):
        auth = {"Authorization": f"Bearer {world.keys['member']}", **headers}
        played = await client.get(media["url"], headers=auth)
        assert played.status_code == status
        assert played.headers["content-type"] == "video/mp4"
        assert played.headers["x-content-type-options"] == "nosniff"
        assert played.headers.get_list("content-security-policy") == [
            "sandbox; default-src 'none'; frame-ancestors 'none'"
        ]
        assert played.headers["cross-origin-resource-policy"] == "same-origin"
        assert played.headers["content-disposition"].startswith("inline;")
    assert played.content == sample.read_bytes()[:10]


@pytest.mark.parametrize(
    "result",
    [
        {"status": "unavailable", "error": "ffprobe_not_found"},
        {"status": "unavailable", "error": "not_isolated"},
        {"status": "failed", "error": "timeout"},
        {"status": "failed", "error": "ffprobe_killed"},
        {"status": "failed", "error": "output_too_large"},
        {"status": "failed", "error": "invalid_output"},
        {"status": "failed", "error": "probe_error"},
        {"status": "failed", "error": "file_missing"},
        {"status": "failed", "error": "unreadable: with a message"},  # not a fixed code: invalid_result
    ],
    ids=lambda r: r["error"],
)
async def test_only_a_clear_verdict_discards(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, result: dict
) -> None:
    from tests.fixtures import meeting_media as tiny

    number = await _meeting(client, world)
    files = {"file": ("call.wav", tiny.wav(), "audio/wav")}
    uploaded = (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).json()
    meeting, _name = await _claim(db_session, world, number)
    assert await apply_result(db_session, meeting.id, uploaded["media"]["attachment_id"], result, utcnow())
    await db_session.commit()
    got = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert got["media_rejected"] is False and got["media"] is not None
    played = await call(client, world, "member", "GET", got["media"]["url"])
    assert played.status_code == 200 and played.content == tiny.wav()
    assert await _rejected_rows(db_session, meeting.id) == []


async def test_many_rejections_in_an_hour_raise_the_alarm(
    admin_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from specivo.services.meeting_media_probe import REJECTION_ALARM_COUNT, recent_rejections

    audit = SecurityAuditService()
    for n in range(REJECTION_ALARM_COUNT + 1):
        await audit.log_event(
            db_session,
            AuditEvent.MEETING_MEDIA_REJECTED,
            user_id=None,
            resource_type="meeting",
            resource_id=900_000 + n,
            project_id=world.project.id,
            details={"number": n, "attachment_id": n, "reason": "unreadable", "main_side": "media"},
        )
    await db_session.commit()
    assert await recent_rejections(db_session, utcnow()) > REJECTION_ALARM_COUNT
    cookies = {"access_token": admin_client.state.token}
    page = (await admin_client.get("/admin/", cookies=cookies)).text
    assert 'data-testid="admin-media-rejections-alarm"' in page


async def test_a_late_rejection_of_a_replaced_upload_leaves_the_new_one(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    from tests.fixtures import meeting_media as tiny

    number = await _meeting(client, world)
    files = {"file": ("call.wav", tiny.wav(), "audio/wav")}
    first = (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).json()
    second = (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).json()
    meeting = await _row(db_session, world, number)
    late = {"status": "failed", "error": "unreadable"}
    assert await apply_result(db_session, meeting.id, first["media"]["attachment_id"], late, utcnow()) is None
    await db_session.commit()
    got = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert got["media_rejected"] is False
    assert got["media"]["attachment_id"] == second["media"]["attachment_id"]
    assert (await call(client, world, "member", "GET", got["media"]["url"])).status_code == 200
    assert await _rejected_rows(db_session, meeting.id) == []


@needs_ffmpeg
async def test_a_stored_result_is_never_probed_again(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    await _probe_now(db_session, world, number)
    meeting = await _row(db_session, world, number)
    assert meeting.media_probe_status == "ok" and meeting.media_attachment_id is not None
    # A late message from a backed-up queue: no claim, so no second verdict on a stored result.
    assert await claim(db_session, meeting.id, meeting.media_attachment_id, utcnow()) is None
    assert (await _row(db_session, world, number)).media_probe_status == "ok"


async def test_a_meeting_attachment_that_is_not_the_recording_is_served_to_nobody(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    from specivo.models.attachment import MEETING_CONTAINER, Attachment
    from specivo.services.meeting_media_access import media_file

    number = await _meeting(client, world)
    meeting = await _row(db_session, world, number)
    stray = Attachment(
        container_type=MEETING_CONTAINER,
        container_id=meeting.id,
        filename="old.mp3",
        disk_filename="meeting-media/stray.mp3",
        content_type="audio/mpeg",
        filesize=3,
        author_id=world.users["author"].id,
    )
    db_session.add(stray)
    await db_session.commit()
    assert await media_file(db_session, world.users["admin"], meeting, stray.id) is None
    for who in ("member", "manager", "admin"):
        got = await call(client, world, who, "GET", f"/api/v1/attachments/{stray.id}/download/")
        assert got.status_code == 404


@needs_ffmpeg
async def test_a_new_upload_after_a_rejection_clears_it(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    number = await _meeting(client, world)
    await _upload(client, world, number, make(media_dir, "silent"), "video/mp4")
    await _probe_now(db_session, world, number)
    await db_session.commit()
    again = await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg")
    assert again["media_rejected"] is False and again["media"]["probe_status"] == "pending"


# ---------------------------------------------------------------------------
# Replace, delete, stale and forged results
# ---------------------------------------------------------------------------


@needs_ffmpeg
async def test_replacing_probes_again_and_deleting_clears(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
) -> None:
    number = await _meeting(client, world)
    first = (await _upload(client, world, number, make(media_dir, "mp3"), "audio/mpeg"))["media"]
    _meeting_row, first_name = await _claim(db_session, world, number)
    old_result = probe(first_name)  # still running while the recording is replaced

    second = (await _upload(client, world, number, make(media_dir, "h264"), "video/mp4"))["media"]
    assert second["probe_status"] == "pending"
    assert second["duration_ms"] is None and second["probe"] is None and second["playable"] == "unknown"

    # A late result of the first recording is dropped.
    meeting = await _row(db_session, world, number)
    assert not await apply_result(db_session, meeting.id, first["attachment_id"], old_result, utcnow())
    assert (await _row(db_session, world, number)).media_probe_status == "pending"

    await _probe_now(db_session, world, number)
    media = await _media(client, world, number)
    assert media["probe_status"] == "ok"
    assert [s["codec"] for s in media["probe"]["streams"]] == ["h264", "aac"]
    assert abs(media["duration_ms"] - 1000) <= 100

    deleted = await call(client, world, "author", "DELETE", f"{world.base}{number}/media/")
    assert deleted.status_code == 200
    meeting = await _row(db_session, world, number)
    assert (meeting.media_probe_status, meeting.media_duration_ms, meeting.media_probe, meeting.media_playable) == (
        None,
        None,
        None,
        None,
    )


async def _tiny_upload(client: AsyncClient, world: World, db: AsyncSession) -> tuple[int, Meeting, int]:
    from tests.fixtures import meeting_media as tiny

    number = await _meeting(client, world)
    files = {"file": ("call.wav", tiny.wav(), "audio/wav")}
    uploaded = (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).json()
    return number, await _row(db, world, number), int(uploaded["media"]["attachment_id"])


async def test_a_forged_result_is_stored_as_failed(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    for forged in (
        {"status": "ok", "duration_ms": -1, "probe": {"streams": [{"type": "audio"}] * 1000}, "playable": "yes"},
        {"status": "ok", "duration_ms": 1000, "playable": "yes"},  # ok without data
        {"status": "failed", "error": "timeout", "extra": "field"},  # unknown fields
        {"status": "ok", "probe": {"streams": [{"type": "audio", "codec": "mp3", "shell": "x"}]}, "duration_ms": 9},
        {"status": "done"},
        "not an object",
    ):
        # Back to pending by hand: invalid_result is final, so no claim would follow it.
        await db_session.execute(
            update(Meeting).where(Meeting.id == meeting.id).values(media_probe_status="pending", media_probe={})
        )
        assert await claim(db_session, meeting.id, attachment_id, utcnow())
        assert await apply_result(db_session, meeting.id, attachment_id, forged, utcnow())
        media = await _media(client, world, number)
        assert media["probe_status"] == "failed" and media["probe_error"] == "invalid_result"
        assert media["playable"] == "unknown" and media["duration_ms"] is None


async def test_storing_a_result_does_not_move_the_lock_version(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    """A client that uploads and then edits with the lock_version it got back must not get a conflict."""
    number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    version = (await _media_meeting(client, world, number))["lock_version"]
    await claim(db_session, meeting.id, attachment_id, utcnow())
    result = {"status": "failed", "error": "timeout"}
    assert await apply_result(db_session, meeting.id, attachment_id, result, utcnow())
    assert (await _media_meeting(client, world, number))["lock_version"] == version
    edited = await call(
        client, world, "author", "PATCH", f"{world.base}{number}/", json={"title": "Renamed", "lock_version": version}
    )
    assert edited.status_code == 200, edited.text


async def _media_meeting(client: AsyncClient, world: World, number: int) -> dict:
    resp = await call(client, world, "member", "GET", f"{world.base}{number}/")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_only_a_pending_recording_takes_a_result(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    _number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    await claim(db_session, meeting.id, attachment_id, utcnow())
    assert await apply_result(db_session, meeting.id, attachment_id, {"status": "failed", "error": "timeout"}, utcnow())
    # A second (replayed or forged) result for the same recording is not taken.
    assert not await apply_result(
        db_session, meeting.id, attachment_id, {"status": "failed", "error": "unreadable"}, utcnow()
    )


async def test_the_sweep_retries_lost_probes_and_gives_up_after_the_attempts(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    _number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    item = (meeting.id, attachment_id)
    later = timedelta(minutes=11)

    # Just uploaded: not yet due; never queued and older than ten minutes: due.
    assert item not in await due_for_probe(db_session, utcnow(), 1000)
    assert item in await due_for_probe(db_session, utcnow() + later, 1000)

    # Queued, then lost: due again ten minutes after each attempt, until the attempts run out.
    for attempt in range(1, MAX_ATTEMPTS + 1):
        await claim(db_session, meeting.id, attachment_id, utcnow())
        assert (await _row(db_session, world, meeting.number)).media_probe["attempts"] == attempt
        assert item not in await due_for_probe(db_session, utcnow(), 1000)
        expected = attempt < MAX_ATTEMPTS
        assert (item in await due_for_probe(db_session, utcnow() + later, 1000)) is expected
    assert await give_up(db_session, utcnow()) == 0  # not yet ten minutes
    assert await give_up(db_session, utcnow() + later) >= 1
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe_status == "failed"
    assert row.media_probe == {"error": "gave_up", "attempts": MAX_ATTEMPTS, "at": row.media_probe["at"]}


@pytest.mark.parametrize(("error", "retried"), [("timeout", True), ("file_missing", True), ("unreadable", False)])
async def test_failures_that_may_pass_are_tried_again_later(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, error: str, retried: bool
) -> None:
    _number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    item = (meeting.id, attachment_id)
    await claim(db_session, meeting.id, attachment_id, utcnow())
    await apply_result(db_session, meeting.id, attachment_id, {"status": "failed", "error": error}, utcnow())
    assert item not in await due_for_probe(db_session, utcnow() + timedelta(hours=1), 1000)
    assert (item in await due_for_probe(db_session, utcnow() + timedelta(hours=7), 1000)) is retried


async def test_an_unavailable_probe_is_tried_again_once_ffprobe_may_be_there(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    _number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    await claim(db_session, meeting.id, attachment_id, utcnow())
    result = {"status": "unavailable", "error": "ffprobe_not_found"}
    await apply_result(db_session, meeting.id, attachment_id, result, utcnow())
    assert (meeting.id, attachment_id) in await due_for_probe(db_session, utcnow() + timedelta(hours=7), 1000)


async def test_a_recording_outside_the_recordings_directory_is_not_handed_over(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    """Only files under meeting-media/ reach the media worker (the only directory it is given)."""
    from specivo.models.attachment import Attachment

    _number, meeting, attachment_id = await _tiny_upload(client, world, db_session)
    attachment = await db_session.get(Attachment, attachment_id)
    assert attachment is not None and attachment.disk_filename.startswith("meeting-media/")
    attachment.disk_filename = attachment.disk_filename.removeprefix("meeting-media/")
    await db_session.flush()
    assert await claim(db_session, meeting.id, attachment_id, utcnow()) is None
    # Marked failed for good, so the sweep does not keep coming back to it.
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe_status == "failed" and row.media_probe["error"] == "outside_media_dir"
    assert (meeting.id, attachment_id) not in await due_for_probe(db_session, utcnow() + timedelta(days=1), 1000)


async def test_a_meeting_with_only_a_media_url_is_not_probed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    created = await create_meeting(client, world, media_url="https://recordings.example.com/weekly")
    assert created["media"] is None
    meeting = await _row(db_session, world, int(created["number"]))
    assert meeting.media_probe_status is None
    assert pending_probes(db_session) == []


# ---------------------------------------------------------------------------
# Transcript length check
# ---------------------------------------------------------------------------


def _clock(seconds: int) -> str:
    return f"00:{seconds // 60:02d}:{seconds % 60:02d}.000"


def _vtt(end_seconds: int) -> bytes:
    """Two cues; the last ends at *end_seconds*."""
    return (
        b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v Alex Kim>We ship on Friday.</v>\n\n"
        + f"{_clock(end_seconds - 3)} --> {_clock(end_seconds)}\n".encode()
        + b"<v Priya Nair>Agreed.</v>\n"
    )


@needs_ffmpeg
@pytest.mark.parametrize(("end_seconds", "codes"), [(70, ["transcript_longer_than_media"]), (62, [])])
async def test_transcript_longer_than_the_recording(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    end_seconds: int,
    codes: list[str],
) -> None:
    number = await _meeting(client, world)
    imported = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/transcript/",
        files={"file": ("c.vtt", _vtt(end_seconds), "text/vtt")},
    )
    assert imported.status_code == 201, imported.text
    await _upload(client, world, number, make(media_dir, "minute"), "audio/mpeg")
    # Before the probe there is no duration, so no warning.
    assert (await _media(client, world, number))["warnings"] == []

    await _probe_now(db_session, world, number)
    media = await _media(client, world, number)
    # Some ffmpeg builds count the padding of an MP3, up to about 0.2 s.
    assert abs(media["duration_ms"] - 60_000) <= 250
    assert [w["code"] for w in media["warnings"]] == codes
    if codes:
        assert media["warnings"][0]["transcript_end_ms"] == end_seconds * 1000


# ---------------------------------------------------------------------------
# Admin dashboard
# ---------------------------------------------------------------------------


async def test_admin_dashboard_shows_what_the_media_worker_found(admin_client: AsyncClient) -> None:
    from specivo.core.redis import get_redis

    cookies = {"access_token": admin_client.state.token}
    redis = await get_redis()
    await redis.delete(TOOLS_REPORT_KEY)
    page = (await admin_client.get("/admin/", cookies=cookies)).text
    assert 'data-testid="admin-media-tools-unknown"' in page

    report = {
        "ffprobe": {"found": True, "path": "/usr/bin/ffprobe", "version": "7.1.5-0+deb13u1"},
        "reported_at": "2026-12-03T08:00:00+00:00",
    }
    await redis.set(TOOLS_REPORT_KEY, json.dumps(report))
    page = (await admin_client.get("/admin/", cookies=cookies)).text
    assert "ffprobe 7.1.5-0+deb13u1" in page
    assert "/usr/bin/ffprobe" not in page

    report["ffprobe"] = {"found": False, "path": None, "version": None}
    await redis.set(TOOLS_REPORT_KEY, json.dumps(report))
    page = (await admin_client.get("/admin/", cookies=cookies)).text
    assert 'data-testid="admin-media-tools-missing"' in page
    await redis.delete(TOOLS_REPORT_KEY)


async def test_the_admin_settings_page_explains_the_risks_of_playing_uploads(admin_client: AsyncClient) -> None:
    cookies = {"access_token": admin_client.state.token}
    page = (await admin_client.get("/admin/settings/", cookies=cookies)).text
    assert 'data-testid="meeting-media-card"' in page and 'data-testid="meeting-media-risks"' in page
    assert "media decoder" in page and "personal metadata" in page
    assert 'type="radio"' not in page.split('data-testid="meeting-media-card"', 1)[1].split("</section>", 1)[0]
