"""A recording whose probe crashed ffprobe: download only, never inline, for anyone.

The stream route refuses it (409 ``media_download_only``) for every request,
a ``Range`` or ``HEAD`` included, and writes no played row; the download
route sends it as ``application/octet-stream``, ``attachment``, audited. The
meeting response and page say why and show no player. Other probe states
keep playing as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service, meeting_media_probe
from specivo.services.auth_service import _make_access_token
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CONTENT = samples.mp3(16 * 1024)
REASON = "The recording could not be checked safely, so it can only be downloaded."
READERS = ("member", "participant", "author", "manager", "admin", "agent")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    await forget_audit_throttle()
    return await build_world(db_session, "MDO")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return target


async def _get(
    client: AsyncClient, world: World, who: str, path: str, rng: str | None = None, *, method: str = "GET"
) -> Response:
    headers = {"Authorization": f"Bearer {world.keys[who]}"}
    if rng:
        headers["Range"] = rng
    return await client.request(method, path, headers=headers)


async def _meeting_with_probe(
    client: AsyncClient, world: World, db: AsyncSession, status: str | None, error: str | None
) -> tuple[int, Meeting]:
    """A meeting with an uploaded MP3 whose stored probe state is *status* (and *error*)."""
    number = int((await create_meeting(client, world))["number"])
    files = {"file": ("board call.mp3", CONTENT, "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    probe = {"error": error, "attempts": 1, "at": "2026-01-05T03:00:00+00:00"} if error else None
    await db.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .values(media_probe_status=status, media_probe=probe, media_playable="unknown" if status else None)
    )
    await db.commit()
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    return number, meeting


async def _crashed(client: AsyncClient, world: World, db: AsyncSession) -> tuple[int, Meeting]:
    return await _meeting_with_probe(client, world, db, "failed", "ffprobe_crashed")


async def _rows(db: AsyncSession, event: str, meeting_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == event, SecurityAuditLog.resource_id == meeting_id
    )
    return list((await db.execute(only_own_audit_rows(stmt.order_by(SecurityAuditLog.id)))).scalars())


def _stream(world: World, number: int) -> str:
    return f"{world.base}{number}/media/stream/"


def _download(world: World, number: int) -> str:
    return f"{world.base}{number}/media/download/"


def _assert_refused(got: Response) -> None:
    assert got.status_code == 409, got.text
    assert CONTENT[:64] not in got.content
    assert "inline" not in got.headers.get("content-disposition", "")
    assert not got.headers.get("content-type", "").startswith("audio/")


async def test_the_stream_refuses_a_crashed_recording_for_every_reader_range_and_method(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, meeting = await _crashed(client, world, db_session)
    url = _stream(world, number)
    for who in READERS:
        got = await _get(client, world, who, url)
        _assert_refused(got)
        error = got.json()["errors"][0]
        assert error["code"] == "media_download_only" and error["message"] == REASON, who
        assert got.headers["x-content-type-options"] == "nosniff"
    for rng in ("bytes=0-", "bytes=0-3", "bytes=100-299", "bytes=-64", "bytes=0-9,100-109"):
        _assert_refused(await _get(client, world, "admin", url, rng))
    head = await _get(client, world, "member", url, method="HEAD")
    assert head.status_code == 409 and head.content == b""
    # Visibility comes first: a reader who may not open the meeting still gets the 404.
    assert (await _get(client, world, "outsider", url)).status_code == 404
    assert await _rows(db_session, "meeting_media_played", meeting.id) == []


async def test_the_download_sends_a_crashed_recording_as_an_opaque_attachment_and_audits_it(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, meeting = await _crashed(client, world, db_session)
    url = _download(world, number)
    for who in READERS:
        got = await _get(client, world, who, url)
        assert got.status_code == 200 and got.content == CONTENT, who
        assert got.headers["content-type"] == "application/octet-stream"
        assert got.headers["content-disposition"] == "attachment; filename*=utf-8''board%20call.mp3"
        assert got.headers["x-content-type-options"] == "nosniff"
        assert got.headers["cache-control"] == "private, no-store"
    part = await _get(client, world, "member", url, "bytes=10-19")
    assert part.status_code == 206 and part.content == CONTENT[10:20]
    assert part.headers["content-type"] == "application/octet-stream"
    assert part.headers["content-disposition"].startswith("attachment;")
    multi = await _get(client, world, "member", url, "bytes=0-9,100-109")
    assert multi.status_code == 206
    assert multi.headers["content-disposition"].startswith("attachment;")
    assert "audio/" not in multi.content.decode("latin-1")
    downloaded = await _rows(db_session, "meeting_media_downloaded", meeting.id)
    assert {row.user_id for row in downloaded} >= {world.user(who).id for who in ("member", "admin")}


async def test_the_meeting_response_says_why_and_has_no_stream_url(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _crashed(client, world, db_session)
    media = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()["media"]
    assert media["download_only"] is True
    assert media["url"] is None
    assert media["download_url"] == _download(world, number)
    assert media["playable"] == "no"
    assert media["unplayable_reason"] == REASON
    assert media["probe_error"] == "ffprobe_crashed"


async def test_the_meeting_page_shows_the_reason_and_a_download_link_but_no_player(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _crashed(client, world, db_session)
    for who in ("member", "admin"):
        jar = {"access_token": _make_access_token(world.user(who), get_settings())}
        html = (await client.get(f"/projects/{world.project.key}/meetings/{number}/", cookies=jar)).text
        assert 'data-testid="meeting-player"' not in html, who
        assert "<audio" not in html and "<video" not in html and "/media/stream/" not in html
        assert 'data-testid="meeting-media-download-only"' in html
        assert REASON in html
        assert f"/meetings/{number}/media/download/" in html
    jar = {"access_token": _make_access_token(world.user("author"), get_settings())}
    speakers = await client.get(f"/projects/{world.project.key}/meetings/{number}/speakers/", cookies=jar)
    assert speakers.status_code == 200
    assert "<audio" not in speakers.text and "/media/stream/" not in speakers.text


async def test_a_new_upload_over_a_crashed_recording_plays_again(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _crashed(client, world, db_session)
    # Other bytes: the same ones stay download only (test_meeting_media_crashed_copy).
    files = {"file": ("second call.mp3", samples.mp3(16 * 1024), "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    assert resp.json()["media"]["download_only"] is False
    got = await _get(client, world, "member", _stream(world, number))
    assert got.status_code == 200 and got.headers["content-disposition"].startswith("inline;")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (None, None),
        ("pending", None),
        ("ok", None),
        ("failed", "gave_up"),
        ("failed", "ffprobe_killed"),
        ("unavailable", "ffprobe_not_found"),
    ],
)
async def test_other_probe_states_keep_playing_inline(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    status: str | None,
    error: str | None,
) -> None:
    number, _ = await _meeting_with_probe(client, world, db_session, status, error)
    media = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()["media"]
    assert media["download_only"] is False and media["url"] == _stream(world, number)
    got = await _get(client, world, "member", _stream(world, number), "bytes=0-3")
    assert got.status_code == 206 and got.content == CONTENT[:4]
    assert got.headers["content-type"] == "audio/mpeg"
    assert got.headers["content-disposition"].startswith("inline;")
    jar = {"access_token": _make_access_token(world.user("member"), get_settings())}
    html = (await client.get(f"/projects/{world.project.key}/meetings/{number}/", cookies=jar)).text
    assert 'data-testid="meeting-player"' in html
