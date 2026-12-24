"""The same bytes as a recording that crashed ffprobe: download only from the upload on, anywhere on the instance.

An upload whose ``content_hash`` matches a recording (in any meeting of any
project) whose probe crashed ffprobe, or that is kept download only, is kept
download only while its own probe is pending, with the usual notice and
nothing about the match; an audit row for instance administrators names the
match. Different bytes play as before. A probe that succeeds lifts the mark,
audited, as for any marked recording.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service, meeting_media_probe
from specivo.services.auth_service import _make_access_token
from specivo.services.meeting_media_access import download_only
from specivo.services.meeting_media_probe import CrashedCopy, apply_result, claim, crashed_copy
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

REASON = "The recording could not be checked safely, so it can only be downloaded."
INHERITED = "meeting_media_download_only_inherited"
OK_RESULT = {
    "status": "ok",
    "duration_ms": 1000,
    "probe": {"container": "mp3", "streams": [{"type": "audio", "codec": "mp3"}]},
}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MCC")


@pytest.fixture(autouse=True)
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return target


@pytest.fixture
def content() -> bytes:
    """Bytes of this test alone (random frames), so no other test's recording matches them."""
    return samples.mp3(16 * 1024)


def _other_base(world: World) -> str:
    return f"/api/v1/projects/{world.other.key}/meetings/"


async def _meeting(client: AsyncClient, world: World, who: str = "author", base: str | None = None) -> int:
    body = {"title": "Weekly planning", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok"}
    if base is None:
        return int((await create_meeting(client, world, who))["number"])
    resp = await call(client, world, who, "POST", base, json=body)
    assert resp.status_code == 201, resp.text
    return int(resp.json()["number"])


async def _upload(
    client: AsyncClient, world: World, number: int, content: bytes, who: str = "author", base: str | None = None
) -> Response:
    files = {"file": ("board call.mp3", content, "audio/mpeg")}
    resp = await call(client, world, who, "POST", f"{base or world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    return resp


async def _row(db: AsyncSession, project_id: int, number: int) -> Meeting:
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == project_id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None
    return meeting


async def _set_probe(db: AsyncSession, meeting: Meeting, status: str, probe: dict[str, Any]) -> None:
    await db.execute(
        update(Meeting).where(Meeting.id == meeting.id).values(media_probe_status=status, media_probe=probe)
    )
    await db.commit()


async def _crashed_source(
    client: AsyncClient, world: World, db: AsyncSession, content: bytes, *, kept: bool = False
) -> Meeting:
    """A meeting of the first project whose recording (*content*) crashed ffprobe, or is kept download only."""
    number = await _meeting(client, world)
    await _upload(client, world, number, content)
    meeting = await _row(db, world.project.id, number)
    if kept:
        await _set_probe(db, meeting, "pending", {"attempts": 0, "download_only": True})
    else:
        await _set_probe(db, meeting, "failed", {"error": "ffprobe_crashed", "attempts": 1, "at": "2026-12-01"})
    return await _row(db, world.project.id, number)


async def _inherited(db: AsyncSession, meeting_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == INHERITED, SecurityAuditLog.resource_id == meeting_id
    )
    return list((await db.execute(only_own_audit_rows(stmt.order_by(SecurityAuditLog.id)))).scalars())


def _assert_download_only(media: dict[str, Any]) -> None:
    assert media["download_only"] is True
    assert media["url"] is None
    assert media["unplayable_reason"] == REASON
    assert media["probe_status"] == "pending"
    assert media["probe_error"] is None


async def test_the_same_bytes_again_in_the_same_meeting_stay_download_only(
    client: AsyncClient, world: World, db_session: AsyncSession, content: bytes
) -> None:
    source = await _crashed_source(client, world, db_session, content)
    old_attachment = source.media_attachment_id
    resp = await _upload(client, world, source.number, content)
    _assert_download_only(resp.json()["media"])
    stream = await call(client, world, "member", "GET", f"{world.base}{source.number}/media/stream/")
    assert stream.status_code == 409
    assert stream.json()["errors"][0]["code"] == "media_download_only"
    row = await _row(db_session, world.project.id, source.number)
    assert row.media_probe == {"attempts": 0, "download_only": True} and download_only(row)
    [audit] = await _inherited(db_session, row.id)
    assert audit.user_id == world.user("author").id and audit.project_id == world.project.id
    assert audit.details["number"] == row.number
    assert audit.details["attachment_id"] == row.media_attachment_id
    assert audit.details["matched_meeting_id"] == row.id
    assert audit.details["matched_attachment_id"] == old_attachment


@pytest.mark.parametrize("kept", [False, True], ids=["crashed", "kept-download-only"])
async def test_the_same_bytes_in_another_meeting_of_the_project_stay_download_only(
    client: AsyncClient, world: World, db_session: AsyncSession, content: bytes, kept: bool
) -> None:
    source = await _crashed_source(client, world, db_session, content, kept=kept)
    number = await _meeting(client, world)
    _assert_download_only((await _upload(client, world, number, content)).json()["media"])
    row = await _row(db_session, world.project.id, number)
    assert download_only(row)
    [audit] = await _inherited(db_session, row.id)
    assert audit.details["matched_meeting_id"] == source.id
    assert audit.details["matched_attachment_id"] == source.media_attachment_id


async def test_the_same_bytes_in_another_project_stay_download_only_and_reveal_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, content: bytes
) -> None:
    source = await _crashed_source(client, world, db_session, content)
    base = _other_base(world)
    plain_number = await _meeting(client, world, "scoped", base)
    plain = (await _upload(client, world, plain_number, samples.mp3(16 * 1024), "scoped", base)).json()
    number = await _meeting(client, world, "scoped", base)
    resp = await _upload(client, world, number, content, "scoped", base)
    body = resp.json()
    _assert_download_only(body["media"])
    # The same shape as any upload: no field hints at a match elsewhere.
    assert set(body) == set(plain) and set(body["media"]) == set(plain["media"])
    home = f"/projects/{world.project.key}/"
    assert home not in resp.text
    same = ("filename", "content_type", "filesize", "probe_status", "probe_error")
    assert {k: body["media"][k] for k in same} == {k: plain["media"][k] for k in same}
    # The meeting as the uploader reads it, over the API and on the page: the usual notice, nothing more.
    got = await call(client, world, "scoped", "GET", f"{base}{number}/")
    assert got.json()["media"] == body["media"]
    assert home not in got.text
    jar = {"access_token": _make_access_token(world.user("scoped"), get_settings())}
    html = (await client.get(f"/projects/{world.other.key}/meetings/{number}/", cookies=jar)).text
    assert 'data-testid="meeting-media-download-only"' in html and REASON in html
    assert home not in html and 'data-testid="meeting-player"' not in html
    # The first project's meeting stays out of reach for that uploader.
    assert (await call(client, world, "scoped", "GET", f"{world.base}{source.number}/")).status_code in (403, 404)
    # Only the instance administrators' audit log names the match.
    row = await _row(db_session, world.other.id, number)
    [audit] = await _inherited(db_session, row.id)
    assert audit.project_id == world.other.id and audit.user_id == world.user("scoped").id
    assert audit.details["matched_meeting_id"] == source.id


async def test_different_bytes_play_as_before(
    client: AsyncClient, world: World, db_session: AsyncSession, content: bytes
) -> None:
    source = await _crashed_source(client, world, db_session, content)
    number = await _meeting(client, world)
    media = (await _upload(client, world, number, samples.mp3(16 * 1024))).json()["media"]
    assert media["download_only"] is False and media["url"] is not None
    row = await _row(db_session, world.project.id, number)
    assert row.media_probe == {"attempts": 0}
    assert await _inherited(db_session, row.id) == []
    # A recording that probed fine passes nothing on either.
    await _set_probe(db_session, source, "ok", {"container": "mp3", "streams": []})
    again = await _meeting(client, world)
    assert (await _upload(client, world, again, content)).json()["media"]["download_only"] is False


async def test_a_probe_that_succeeds_lifts_the_inherited_mark_audited(
    client: AsyncClient, world: World, db_session: AsyncSession, content: bytes
) -> None:
    await _crashed_source(client, world, db_session, content)
    number = await _meeting(client, world)
    await _upload(client, world, number, content)
    row = await _row(db_session, world.project.id, number)
    assert row.media_attachment_id is not None
    ids = (row.id, row.media_attachment_id)
    # Pending through a failure that may pass: still download only.
    await claim(db_session, *ids, utcnow())
    await apply_result(db_session, *ids, {"status": "failed", "error": "timeout"}, utcnow())
    assert download_only(await _row(db_session, world.project.id, number))
    await claim(db_session, *ids, utcnow())
    assert await apply_result(db_session, *ids, OK_RESULT, utcnow())
    await db_session.flush()
    row = await _row(db_session, world.project.id, number)
    assert row.media_probe_status == "ok" and not download_only(row)
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == "meeting_media_download_only_lifted", SecurityAuditLog.resource_id == row.id
    )
    lifted = list((await db_session.execute(only_own_audit_rows(stmt))).scalars())
    assert [(r.user_id, r.details) for r in lifted] == [(None, {"number": number, "attachment_id": ids[1]})]


async def test_the_lookup_finds_nothing_for_an_empty_or_unknown_hash(db_session: AsyncSession) -> None:
    assert await crashed_copy(db_session, "") is None
    assert await crashed_copy(db_session, "0" * 64) is None


async def test_only_a_meeting_s_current_recording_matches(
    client: AsyncClient, world: World, db_session: AsyncSession, content: bytes
) -> None:
    source = await _crashed_source(client, world, db_session, content)
    attachment = await db_session.get(Attachment, source.media_attachment_id)
    assert attachment is not None and attachment.content_hash
    # Another container with the same bytes (an issue's file) is not a recording.
    db_session.add(
        Attachment(
            container_type="Issue",
            container_id=1,
            filename="notes.mp3",
            disk_filename=f"issue-{attachment.disk_filename.rsplit('/', 1)[-1]}",
            filesize=attachment.filesize,
            author_id=world.user("author").id,
            content_hash=attachment.content_hash,
        )
    )
    await db_session.flush()
    assert await crashed_copy(db_session, attachment.content_hash) == CrashedCopy(source.id, attachment.id)
    # Once the meeting no longer holds it, nothing matches.
    deleted = await call(client, world, "author", "DELETE", f"{world.base}{source.number}/media/")
    assert deleted.status_code in (200, 204), deleted.text
    assert await crashed_copy(db_session, attachment.content_hash) is None


async def test_the_lookup_inlines_the_container_type_for_the_partial_index() -> None:
    """``ix_attachments_meeting_content_hash`` is partial: a bound type misses it in a generic plan."""
    from sqlalchemy.dialects import postgresql

    stmt = meeting_media_probe.crashed_copy_statement("0" * 64)
    sql = str(stmt.compile(dialect=postgresql.asyncpg.dialect(), compile_kwargs={"render_postcompile": True}))
    assert "attachments.container_type = 'Meeting'" in sql
