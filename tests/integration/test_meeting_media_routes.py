"""A meeting's recording on its own routes: ``.../media/stream/`` and ``.../media/download/``, and their audit rows.

The stream plays the recording inline with range requests and the hardened
file headers; the download sends the same file as an attachment. Both are
for everyone who may open the meeting. The generic attachment routes refuse
recordings to everyone, administrators included. Permissions are checked
with non-admin users, agents and their people.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import (
    attachment_service,
    audit_throttle,
    audit_throttle_local,
    meeting_media_files,
    meeting_media_probe,
)
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.factories.user import TEST_PASSWORD
from specivo.testing.sql_recorder import recorded_statements
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SANDBOX = "sandbox; default-src 'none'; frame-ancestors 'none'"
CONTENT = samples.mp3(64 * 1024)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    await forget_audit_throttle()
    return await build_world(db_session, "MRT")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return target


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def _stream(world: World, number: int) -> str:
    return f"{world.base}{number}/media/stream/"


def _download(world: World, number: int) -> str:
    return f"{world.base}{number}/media/download/"


async def _get(
    client: AsyncClient,
    world: World,
    who: str | None,
    path: str,
    rng: str | None = None,
    *,
    method: str = "GET",
    ip: str | None = None,
) -> Response:
    headers = {"Range": rng} if rng else {}
    if who is not None:
        headers["Authorization"] = f"Bearer {world.keys[who]}"
    if ip is not None:
        headers["X-Forwarded-For"] = ip
    return await client.request(method, path, headers=headers)


async def _meeting_with_upload(
    client: AsyncClient, world: World, content: bytes = CONTENT, **fields: object
) -> tuple[int, dict]:
    number = int((await create_meeting(client, world, **fields))["number"])
    files = {"file": ("board call.mp3", content, "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    return number, resp.json()


async def _row(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    await db.refresh(meeting)
    return meeting


async def _audit_rows(db: AsyncSession, event: str, meeting_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == event, SecurityAuditLog.resource_id == meeting_id
    )
    return list((await db.execute(only_own_audit_rows(stmt.order_by(SecurityAuditLog.id)))).scalars())


def _assert_hardened(got: Response, content_type: str | None, disposition: str | None) -> None:
    if content_type is not None:
        assert got.headers["content-type"] == content_type
    if disposition is not None:
        assert got.headers["content-disposition"].startswith(f"{disposition};")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers.get_list("content-security-policy") == [SANDBOX]
    assert got.headers["cross-origin-resource-policy"] == "same-origin"
    assert got.headers["cache-control"] == "private, no-store"


@pytest.fixture
def behind_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust the test client's peer, so ``X-Forwarded-For`` names the client (as compose trusts nginx)."""
    monkeypatch.setattr(get_settings(), "trusted_proxies", ["127.0.0.1/32"])


# ---------------------------------------------------------------------------
# The stream and the download: ranges and headers
# ---------------------------------------------------------------------------


async def test_the_stream_plays_with_exact_ranges_and_hardened_headers_on_every_answer(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    number, body = await _meeting_with_upload(client, world)
    url = _stream(world, number)
    assert body["media"]["url"] == url and body["media"]["download_url"] == _download(world, number)

    whole = await _get(client, world, "member", url)
    assert whole.status_code == 200 and whole.content == CONTENT
    assert whole.headers["accept-ranges"] == "bytes"
    _assert_hardened(whole, "audio/mpeg", "inline")
    size = len(CONTENT)
    for rng, start, end in (
        ("bytes=0-3", 0, 3),
        ("bytes=100-299", 100, 299),
        ("bytes=10000-", 10000, size - 1),
        ("bytes=-64", size - 64, size - 1),
    ):
        part = await _get(client, world, "participant", url, rng)
        assert part.status_code == 206, rng
        assert part.content == CONTENT[start : end + 1], rng
        assert part.headers["content-range"] == f"bytes {start}-{end}/{size}"
        _assert_hardened(part, "audio/mpeg", "inline")

    multi = await _get(client, world, "member", url, "bytes=0-9,100-109")
    assert multi.status_code == 206
    assert multi.headers["content-type"].startswith("multipart/byteranges; boundary=")
    _assert_hardened(multi, None, "inline")
    assert CONTENT[0:10] in multi.content and CONTENT[100:110] in multi.content

    beyond = await _get(client, world, "member", url, f"bytes={size + 10}-")
    assert beyond.status_code == 416
    assert beyond.headers["content-range"] == f"bytes */{size}"
    malformed = await _get(client, world, "member", url, "bytes=20-10")
    assert malformed.status_code == 400
    for refused in (beyond, malformed):
        _assert_hardened(refused, None, None)


async def test_the_download_is_the_same_file_as_an_attachment_for_every_reader(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    for who in ("member", "participant", "author", "meeting_only", "manager", "admin", "agent"):
        got = await _get(client, world, who, _download(world, number))
        assert got.status_code == 200 and got.content == CONTENT, who
        _assert_hardened(got, "audio/mpeg", "attachment")
        assert got.headers["content-disposition"] == "attachment; filename*=utf-8''board%20call.mp3"
    part = await _get(client, world, "member", _download(world, number), "bytes=10-19")
    assert part.status_code == 206 and part.content == CONTENT[10:20]
    _assert_hardened(part, "audio/mpeg", "attachment")
    # The admin-only "original" route of earlier drafts does not exist.
    assert (await _get(client, world, "admin", f"{world.base}{number}/media/original/")).status_code in (404, 405)


async def test_head_answers_the_headers_and_writes_no_audit_row(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    for url, disposition in ((_stream(world, number), "inline"), (_download(world, number), "attachment")):
        got = await _get(client, world, "member", url, method="HEAD")
        assert got.status_code == 200 and got.content == b""
        assert got.headers["content-length"] == str(len(CONTENT))
        _assert_hardened(got, "audio/mpeg", disposition)
        assert (await _get(client, world, "outsider", url, method="HEAD")).status_code == 404
    for event in ("meeting_media_played", "meeting_media_downloaded"):
        assert await _audit_rows(db_session, event, meeting.id) == []


async def test_a_range_request_selects_the_recording_once(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    with recorded_statements(db_session) as statements:
        got = await _get(client, world, "member", _stream(world, number), "bytes=0-9")
    assert got.status_code == 206
    reads = [s for s in statements if s.lstrip().upper().startswith("SELECT") and "FROM attachments" in s]
    assert len(reads) == 1, reads


# ---------------------------------------------------------------------------
# One 404 for everything that is not there to serve
# ---------------------------------------------------------------------------


async def test_a_missing_or_vanishing_file_is_the_same_404_as_a_missing_meeting(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    empty = int((await create_meeting(client, world))["number"])
    missing = await _get(client, world, "member", _stream(world, 99999))
    assert missing.status_code == 404
    assert (await _get(client, world, "member", _stream(world, empty))).json() == missing.json()

    # Removed after the route found it, before the response opened it: the same 404, never a cut-off 200.
    real_file = meeting_media_files._file

    async def vanishing(*args: Any, **kwargs: Any) -> meeting_media_files.ServedFile:
        served = await real_file(*args, **kwargs)
        served.path.unlink()
        return served

    monkeypatch.setattr(meeting_media_files, "_file", vanishing)
    for url in (_stream(world, number), _download(world, number)):
        got = await _get(client, world, "member", url, "bytes=0-9")
        assert got.status_code == 404 and got.json() == missing.json(), url
    monkeypatch.undo()
    meeting = await _row(db_session, world, number)
    events = ("meeting_media_played", "meeting_media_downloaded")
    before = [len(await _audit_rows(db_session, event, meeting.id)) for event in events]

    # Gone before the request (purged by hand, a lost volume): the same 404, and no row.
    assert _files(upload_dir) == []
    await forget_audit_throttle()
    for url in (_stream(world, number), _download(world, number)):
        got = await _get(client, world, "member", url)
        assert got.status_code == 404 and got.json() == missing.json(), url
    assert [len(await _audit_rows(db_session, event, meeting.id)) for event in events] == before


async def test_a_file_removed_after_the_response_opened_it_is_still_sent_whole(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.api.file_responses import HardenedFileResponse

    number, _ = await _meeting_with_upload(client, world)
    real = HardenedFileResponse.set_stat_headers

    def then_removed(self: HardenedFileResponse, found: Any) -> None:
        real(self, found)
        Path(self.path).unlink(missing_ok=True)  # the file is open already

    monkeypatch.setattr(HardenedFileResponse, "set_stat_headers", then_removed)
    got = await _get(client, world, "member", _stream(world, number), "bytes=0-")
    assert got.status_code == 206 and got.content == CONTENT


async def test_only_digits_name_a_meeting_on_the_media_routes(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    """Pydantic reads ``+1`` or ``1.0`` as 1; the routes do not, so no request reaches them around nginx's location."""
    number, _ = await _meeting_with_upload(client, world)
    assert number == 1
    for odd in ("+1", "1.0", "1_0", "%201", "01e0"):
        for route in ("stream", "download"):
            got = await _get(client, world, "member", f"{world.base}{odd}/media/{route}/")
            assert got.status_code == 404, (odd, route)
    assert (await _get(client, world, "member", _stream(world, number), "bytes=0-0")).status_code == 206


async def test_the_rows_are_written_before_the_response_not_held_for_its_end(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held events are written after the whole body is sent; recording rows must not wait for that."""
    held: list[str] = []
    real_hold = audit_throttle._hold

    def recording_hold(key: str, event: dict, policy: audit_throttle.Policy) -> bool:
        held.append(key)
        return real_hold(key, event, policy)

    monkeypatch.setattr(audit_throttle, "_hold", recording_hold)
    number, _ = await _meeting_with_upload(client, world)
    assert (await _get(client, world, "member", _stream(world, number), "bytes=0-9")).status_code == 206
    assert (await _get(client, world, "member", _download(world, number))).status_code == 200
    assert (await _get(client, world, "member", _download(world, number), "bytes=5-")).status_code == 206
    assert not [key for key in held if key.startswith(("meeting_media_played", "meeting_media_downloaded"))]


async def test_an_attachment_of_another_meeting_is_never_served(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    """Even if a meeting's row named another meeting's recording (a bug, a hand edit), it is 404."""
    first, _ = await _meeting_with_upload(client, world)
    second, _ = await _meeting_with_upload(client, world, samples.wav())
    meeting = await _row(db_session, world, first)
    other = await _row(db_session, world, second)
    meeting.media_attachment_id = other.media_attachment_id
    await db_session.commit()
    for url in (_stream(world, first), _download(world, first)):
        assert (await _get(client, world, "admin", url)).status_code == 404
    assert (await _get(client, world, "admin", _stream(world, second))).status_code == 200


# ---------------------------------------------------------------------------
# The generic attachment routes
# ---------------------------------------------------------------------------


async def test_the_generic_attachment_routes_refuse_recordings_to_everyone(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, body = await _meeting_with_upload(client, world)
    attachment_id = body["media"]["attachment_id"]
    for who in ("admin", "manager", "author", "member"):
        for path in ("download/", "", "thumbnail/"):
            got = await _get(client, world, who, f"/api/v1/attachments/{attachment_id}/{path}", "bytes=0-3")
            assert got.status_code == 404, (who, path)
            assert "board call" not in got.text
        deleted = await call(client, world, who, "DELETE", f"/api/v1/attachments/{attachment_id}/")
        assert deleted.status_code == 404, who
        patched = await call(
            client, world, who, "PATCH", f"/api/v1/attachments/{attachment_id}/", json={"description": "x"}
        )
        assert patched.status_code == 404, who
    # Exactly the answer for an id that does not exist.
    missing = await _get(client, world, "admin", "/api/v1/attachments/2147480000/download/")
    refused = await _get(client, world, "admin", f"/api/v1/attachments/{attachment_id}/download/")
    assert missing.json()["errors"][0]["code"] == refused.json()["errors"][0]["code"]
    assert len(_files(upload_dir)) == 1  # nothing was deleted
    meeting = await _row(db_session, world, number)
    assert await _audit_rows(db_session, "meeting_media_played", meeting.id) == []


async def test_the_generic_download_keeps_its_headers_on_416_and_400(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path
) -> None:
    from tests.integration.meeting_world import add_issue

    issue = await add_issue(db_session, world, "files")
    uploaded = await call(
        client,
        world,
        "author",
        "POST",
        "/api/v1/attachments/",
        files={"file": ("notes.txt", b"0123456789" * 10, "text/plain")},
        data={"container_type": "Issue", "container_id": str(issue.id)},
    )
    assert uploaded.status_code == 201, uploaded.text
    url = f"/api/v1/attachments/{uploaded.json()['id']}/download/"
    for rng, status in (("bytes=500-", 416), ("bytes=9-3", 400), ("bytes=0-3", 206)):
        got = await _get(client, world, "member", url, rng)
        assert got.status_code == status, rng
        assert got.headers.get_list("content-security-policy") == [SANDBOX], rng
        assert got.headers["cross-origin-resource-policy"] == "same-origin", rng
        assert got.headers["x-content-type-options"] == "nosniff", rng


# ---------------------------------------------------------------------------
# Who may play
# ---------------------------------------------------------------------------


async def test_who_may_play_and_download_a_project_meeting_and_a_restricted_one(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    open_number, _ = await _meeting_with_upload(client, world)
    people = [{"user_id": world.user("participant").id}]
    closed_number, _ = await _meeting_with_upload(
        client, world, title="Board call", visibility="participants", participants=people
    )
    expected = {
        # who: (project meeting, restricted meeting)
        "author": (200, 200),
        "participant": (200, 200),
        "member": (200, 404),
        "meeting_only": (200, 404),
        "manager": (200, 404),  # not a participant: like a private issue
        "admin": (200, 200),
        "issues_only": (404, 404),
        "outsider": (404, 404),
        "scoped": (404, 404),  # its key reaches the other project only
        "agent": (200, 404),
        "agent_for_author": (200, 404),  # its person opens it, the account itself does not
    }
    for route in (_stream, _download):
        for who, (open_status, closed_status) in expected.items():
            assert (await _get(client, world, who, route(world, open_number))).status_code == open_status, who
            assert (await _get(client, world, who, route(world, closed_number))).status_code == closed_status, who
        assert (await _get(client, world, None, route(world, open_number))).status_code == 401


async def test_an_agent_whose_person_may_not_open_the_meeting_gets_404_and_is_audited(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    """The account is a participant; the member it works for is not: 404, as for a missing meeting, and audited."""
    people = [{"user_id": world.user(name).id} for name in ("participant", "agent")]
    number, _ = await _meeting_with_upload(
        client, world, title="Board call", visibility="participants", participants=people
    )
    meeting = await _row(db_session, world, number)
    for url in (_stream(world, number), _download(world, number)):
        got = await _get(client, world, "agent", url, "bytes=0-3")
        assert got.status_code == 404
        assert got.json() == (await _get(client, world, "agent", f"{world.base}99999/media/stream/")).json()
        await forget_audit_throttle()
    agent_id = world.user("agent").id
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == agent_id
    )
    refusals = list((await db_session.execute(only_own_audit_rows(stmt))).scalars())
    assert len(refusals) == 2
    for row in refusals:
        assert row.details["reason"] == "on_behalf_of_not_permitted"
        assert row.details["on_behalf_of"] == world.user("member").id
        assert row.permission == "view_meetings" and row.project_id == world.project.id
        assert row.resource_id is None  # never the meeting
    for event in ("meeting_media_played", "meeting_media_downloaded"):
        assert await _audit_rows(db_session, event, meeting.id) == []


# ---------------------------------------------------------------------------
# Audit: played
# ---------------------------------------------------------------------------


async def test_many_range_requests_write_one_played_row_an_hour(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _stream(world, number)
    for start in range(0, 2000, 100):
        assert (await _get(client, world, "member", url, f"bytes={start}-{start + 99}")).status_code == 206
    assert (await _get(client, world, "member", url)).status_code == 200
    rows = await _audit_rows(db_session, "meeting_media_played", meeting.id)
    assert len(rows) == 1
    row = rows[0]
    assert row.user_id == world.user("member").id and row.project_id == world.project.id
    assert row.resource_type == "meeting"
    assert row.details["attachment_id"] == meeting.media_attachment_id
    assert row.details["number"] == number and row.details["api_key_id"] is not None
    assert "suppressed" not in row.details
    assert "board call" not in str(row.details)

    # The next hour is a new row; its repeats are not.
    later = utcnow() + timedelta(hours=1)
    monkeypatch.setattr(meeting_media_files, "utcnow", lambda: later)
    for _ in range(3):
        assert (await _get(client, world, "member", url, "bytes=0-9")).status_code == 206
    assert len(await _audit_rows(db_session, "meeting_media_played", meeting.id)) == 2

    # Another person is a row of their own; a 404 writes nothing; a download is not a playback.
    assert (await _get(client, world, "author", url, "bytes=0-9")).status_code == 206
    assert (await _get(client, world, "outsider", url, "bytes=0-9")).status_code == 404
    assert (await _get(client, world, "member", _download(world, number))).status_code == 200
    rows = await _audit_rows(db_session, "meeting_media_played", meeting.id)
    assert sorted(r.user_id for r in rows) == sorted([world.user("member").id] * 2 + [world.user("author").id])


async def test_a_second_address_in_the_same_hour_is_a_row_of_its_own(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, behind_proxy: None
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _stream(world, number)
    for ip in ("203.0.113.5", "203.0.113.5", "198.51.100.7", "198.51.100.7"):
        assert (await _get(client, world, "member", url, "bytes=0-9", ip=ip)).status_code == 206
    # Two addresses of one IPv6 /64 are one address group.
    for ip in ("2001:db8:1:2::10", "2001:db8:1:2::20"):
        assert (await _get(client, world, "member", url, "bytes=0-9", ip=ip)).status_code == 206
    rows = await _audit_rows(db_session, "meeting_media_played", meeting.id)
    assert [r.ip_address for r in rows] == ["203.0.113.5", "198.51.100.7", "2001:db8:1:2::10"]


async def test_an_api_key_counts_apart_from_its_owners_browser_session(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _stream(world, number)
    member = world.user("member")

    signed_in = await client.post("/api/v1/auth/login/", json={"login": member.login, "password": TEST_PASSWORD})
    assert signed_in.status_code == 200, signed_in.text
    # The session cookie is Secure, so the test client does not send it back by itself.
    client.cookies.set("access_token", signed_in.cookies["access_token"])
    for _ in range(3):
        assert (await client.get(url, headers={"Range": "bytes=0-9"})).status_code == 206
    client.cookies.clear()
    for _ in range(3):
        assert (await _get(client, world, "member", url, "bytes=0-9")).status_code == 206

    rows = await _audit_rows(db_session, "meeting_media_played", meeting.id)
    assert [r.user_id for r in rows] == [member.id, member.id]
    session_row, key_row = rows
    assert session_row.details["api_key_id"] is None
    assert key_row.details["api_key_id"] is not None


async def test_while_valkey_is_down_each_worker_keeps_the_hour_itself(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _stream(world, number)
    monkeypatch.setattr(audit_throttle_local, "LOCAL_WINDOWS", OrderedDict())

    async def valkey_down() -> None:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(audit_throttle, "get_redis", valkey_down)
    # Only seeks and later chunks, never byte 0: still one row, not none and not one per request.
    for start in range(100, 2000, 100):
        assert (await _get(client, world, "member", url, f"bytes={start}-{start + 99}")).status_code == 206
    rows = await _audit_rows(db_session, "meeting_media_played", meeting.id)
    assert len(rows) == 1 and rows[0].details["attachment_id"] == meeting.media_attachment_id
    assert (await _get(client, world, "author", url, "bytes=1-")).status_code == 206
    assert len(await _audit_rows(db_session, "meeting_media_played", meeting.id)) == 2


async def test_while_valkey_is_down_one_byte_downloads_write_one_row_per_worker(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _download(world, number)
    monkeypatch.setattr(audit_throttle_local, "LOCAL_WINDOWS", OrderedDict())
    monkeypatch.setattr(audit_throttle_local, "LOCAL_COUNTS", {})

    async def valkey_down() -> None:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(audit_throttle, "get_redis", valkey_down)
    for _ in range(50):
        assert (await _get(client, world, "member", url, "bytes=0-0")).status_code == 206
    rows = await _audit_rows(db_session, "meeting_media_downloaded", meeting.id)
    assert len(rows) == 1 and not rows[0].details.get("partial")
    # The 49 left out wait in this process for the key's next row.
    assert sum(kept.taken.events for kept in audit_throttle_local.LOCAL_COUNTS.values()) == 49


@pytest.mark.usefixtures("behind_proxy")
async def test_rotating_addresses_cannot_flood_played_rows(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import audit_address_cap, meeting_media_files

    # The cap counts per UTC hour: pin the hour, so a run that crosses one does not open a second window.
    hour = meeting_media_files._hour()
    monkeypatch.setattr(meeting_media_files, "_hour", lambda: hour)

    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _stream(world, number)
    # Thirty /64 groups of one /48, two requests each.
    for n in range(30):
        for _ in range(2):
            assert (await _get(client, world, "member", url, "bytes=0-9", ip=f"2001:db8:0:{n:x}::1")).status_code == 206
    rows = await _audit_rows(db_session, "meeting_media_played", meeting.id)
    cap = audit_address_cap.MAX_ADDRESS_ROWS
    assert len([r for r in rows if "address_cap" not in r.details]) == cap
    assert len([r for r in rows if r.details.get("address_cap") == cap]) == 1


# ---------------------------------------------------------------------------
# Audit: downloaded
# ---------------------------------------------------------------------------


async def test_a_download_is_one_row_however_it_is_split(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _download(world, number)
    # A download split in three ranges, and another person's plain download.
    for rng in ("bytes=0-999", "bytes=1000-1999", "bytes=2000-"):
        assert (await _get(client, world, "member", url, rng)).status_code == 206
    assert (await _get(client, world, "manager", url)).status_code == 200
    assert (await _get(client, world, "outsider", url)).status_code == 404
    rows = await _audit_rows(db_session, "meeting_media_downloaded", meeting.id)
    whole = [r for r in rows if not r.details.get("partial")]
    parts = [r for r in rows if r.details.get("partial")]
    assert [r.user_id for r in whole] == [world.user(w).id for w in ("member", "manager")]
    # The rest of the split download: one partial row for the hour, its repeats counted, not written.
    assert [r.user_id for r in parts] == [world.user("member").id]
    for row in rows:
        assert row.details["attachment_id"] == meeting.media_attachment_id and row.details["number"] == number
        assert row.resource_type == "meeting" and row.project_id == world.project.id
        assert "board call" not in str(row.details)
    # A download is not a playback.
    assert await _audit_rows(db_session, "meeting_media_played", meeting.id) == []


async def test_repeated_downloads_are_counted_not_written(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _download(world, number)
    for _ in range(25):
        assert (await _get(client, world, "member", url, "bytes=0-0")).status_code == 206
    assert len(await _audit_rows(db_session, "meeting_media_downloaded", meeting.id)) == 1
    await forget_audit_throttle()  # as if the minute had passed
    assert (await _get(client, world, "member", url)).status_code == 200
    rows = await _audit_rows(db_session, "meeting_media_downloaded", meeting.id)
    assert len(rows) == 2 and rows[1].details["suppressed"] == 24


async def test_every_range_of_the_download_route_leaves_a_row_by_the_bytes_it_is_sent(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    url = _download(world, number)
    size = len(CONTENT)

    async def kinds() -> list[str]:
        rows = await _audit_rows(db_session, "meeting_media_downloaded", meeting.id)
        return ["partial" if r.details.get("partial") else "whole" for r in rows]

    for rng, if_range, status, body, kind in (
        (f"bytes=-{size}", None, 206, CONTENT, "whole"),  # a suffix range covering the whole file
        (f"bytes=-{size * 4}", None, 206, CONTENT, "whole"),
        ("bytes=5-9,0-4", None, 206, CONTENT[:10], "whole"),  # byte 0 in a later part, merged by Starlette
        ("bytes=,0-", None, 206, CONTENT, "whole"),  # an empty part, skipped by Starlette
        ("BYTES = 0-99", None, 206, CONTENT[:100], "whole"),  # odd case and spacing that Starlette still serves
        ("bytes=1-", '"no-such-etag"', 200, CONTENT, "whole"),  # If-Range that does not match: the whole file
        ("bytes=1-", None, 206, CONTENT[1:], "partial"),  # all but the first byte: a row all the same
        ("bytes=1000-1999", None, 206, CONTENT[1000:2000], "partial"),
        (f"bytes={size + 1}-", None, 416, None, None),
        ("bytes=9-3", None, 400, None, None),
    ):
        await forget_audit_throttle()
        before = await kinds()
        headers = {"Range": rng, "Authorization": f"Bearer {world.keys['member']}"}
        if if_range is not None:
            headers["If-Range"] = if_range
        got = await client.get(url, headers=headers)
        assert got.status_code == status, rng
        if body is not None:
            assert got.content == body, rng
        assert await kinds() == before + ([kind] if kind else []), rng


async def test_an_agents_download_row_names_its_person(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number, _ = await _meeting_with_upload(client, world)
    meeting = await _row(db_session, world, number)
    assert (await _get(client, world, "agent", _download(world, number))).status_code == 200
    assert (await _get(client, world, "agent", _stream(world, number), "bytes=5-9")).status_code == 206
    for event in ("meeting_media_downloaded", "meeting_media_played"):
        rows = await _audit_rows(db_session, event, meeting.id)
        assert len(rows) == 1, event
        assert rows[0].user_id == world.user("agent").id
        assert rows[0].details["on_behalf_of"] == world.user("member").id


# ---------------------------------------------------------------------------
# The meeting's URLs
# ---------------------------------------------------------------------------


async def test_the_meeting_points_at_its_own_routes(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number, _ = await _meeting_with_upload(client, world)
    for who in ("member", "manager"):
        media = (await call(client, world, who, "GET", f"{world.base}{number}/")).json()["media"]
        assert media["url"] == _stream(world, number), who
        assert media["download_url"] == _download(world, number), who
    listed = (await call(client, world, "manager", "GET", world.base)).json()["items"]
    media = next(m["media"] for m in listed if m["number"] == number)
    assert media["url"] == _stream(world, number)
    assert "/attachments/" not in str(media)
