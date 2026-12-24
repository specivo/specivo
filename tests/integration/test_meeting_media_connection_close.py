"""Every refusal of a meeting recording upload closes the connection; a stored upload does not.

A refused upload answers ``Connection: close`` whatever refused it: the auth
dependency (401), the CSRF middleware (403), the meeting checks (403, 404),
the bounds checked before the body (413 quota and declared size, 429, 507),
the checks while it arrives (415, 422, 408) and the credential recheck once it
is in (401). uvicorn then closes the connection after the answer instead of
reading the rest of the body. Other routes keep their connection on a refusal.
"""

from __future__ import annotations

from collections import namedtuple
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.auth import ApiKey
from specivo.models.meeting import Meeting
from specivo.services import attachment_service, meeting_media_limits
from specivo.services.meeting_media_limits import GB, upload_slot
from tests.factories.user import TEST_PASSWORD
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

Usage = namedtuple("Usage", "total used free")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MMC")


@pytest.fixture(autouse=True)
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Attachments in a temporary directory, and every bound off unless a test turns it on."""
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    for name in ("meeting_media_project_quota_gb", "meeting_media_max_concurrent_uploads", "meeting_media_min_free_gb"):
        monkeypatch.setattr(get_settings(), name, 0)
    return target


async def _meeting(client: AsyncClient, world: World) -> int:
    return int((await create_meeting(client, world, "author"))["number"])


async def _upload(
    client: AsyncClient, world: World, number: int, content: bytes = b"", who: str | None = "author", **kwargs: Any
) -> Response:
    files = {"file": ("call.mp3", content or samples.mp3(), "audio/mpeg")}
    return await call(client, world, who, "POST", f"{world.base}{number}/media/", files=files, **kwargs)


async def _post(world: World, client: AsyncClient, number: int, content: Any, boundary: str) -> Response:
    """POST a raw multipart body as the author."""
    headers = {
        "Authorization": f"Bearer {world.keys['author']}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    return await client.post(f"{world.base}{number}/media/", content=content, headers=headers)


def _closes(resp: Response, status: int, code: str | None = None) -> None:
    assert resp.status_code == status, resp.text
    if code is not None:
        assert resp.json()["errors"][0]["code"] == code, resp.text
    assert resp.headers.get_list("connection") == ["close"]


async def test_a_stored_upload_keeps_the_connection(client: AsyncClient, world: World) -> None:
    resp = await _upload(client, world, await _meeting(client, world))
    assert resp.status_code == 201, resp.text
    assert "connection" not in resp.headers


async def test_no_credentials_is_401_and_closes(client: AsyncClient, world: World) -> None:
    _closes(await _upload(client, world, await _meeting(client, world), who=None), 401)


async def test_a_reader_without_manage_meetings_is_403_and_closes(client: AsyncClient, world: World) -> None:
    _closes(await _upload(client, world, await _meeting(client, world), who="member"), 403)


async def test_an_unknown_meeting_is_404_and_closes(client: AsyncClient, world: World) -> None:
    _closes(await _upload(client, world, 9999), 404, "not_found")


async def test_a_csrf_refusal_closes(client: AsyncClient, world: World) -> None:
    """A browser session whose CSRF token does not match is refused by the middleware, before any route."""
    number = await _meeting(client, world)
    login = {"login": world.user("author").login, "password": TEST_PASSWORD}
    resp = await client.post("/api/v1/auth/login/", json=login)
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    client.cookies.clear()
    files = {"file": ("call.mp3", samples.mp3(), "audio/mpeg")}
    resp = await client.post(
        f"{world.base}{number}/media/",
        files=files,
        headers={"Cookie": f"access_token={token}; csrf_token=one", "X-CSRF-Token": "another"},
    )
    _closes(resp, 403)


async def test_a_declared_size_over_the_limit_is_413_and_closes(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_size_mb", 1)
    number = await _meeting(client, world)
    _closes(await _upload(client, world, number, samples.mp3(2 * 1024 * 1024)), 413, "media_too_large")


async def test_a_full_quota_is_413_and_closes(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_project_quota_gb", 1)
    number = await _meeting(client, world)
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting is not None
    filler = Attachment(
        container_type=MEETING_CONTAINER,
        container_id=meeting.id,
        filename="old.mp3",
        disk_filename=f"meeting-media/filler-{meeting.id}.mp3",
        content_type="audio/mpeg",
        filesize=GB,
        author_id=world.user("author").id,
    )
    db_session.add(filler)
    await db_session.flush()
    meeting.media_attachment_id = filler.id
    await db_session.commit()
    other = await _meeting(client, world)
    _closes(await _upload(client, world, other), 413, "media_quota_exceeded")


async def test_uploads_busy_is_429_and_closes(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads", 1)
    number = await _meeting(client, world)
    async with upload_slot(world.user("author").id):
        resp = await _upload(client, world, number)
    _closes(resp, 429, "media_uploads_busy")
    assert resp.headers["retry-after"] == str(meeting_media_limits.BUSY_RETRY_AFTER_SECONDS)


async def test_short_of_free_space_is_507_and_closes(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_min_free_gb", 2)
    monkeypatch.setattr(meeting_media_limits.shutil, "disk_usage", lambda _path: Usage(100 * GB, 99 * GB, GB))
    number = await _meeting(client, world)
    _closes(await _upload(client, world, number), 507, "insufficient_storage")


async def test_a_file_that_is_not_a_recording_is_415_and_closes(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world)
    _closes(await _upload(client, world, number, samples.pdf()), 415, "media_type_not_allowed")


async def test_a_malformed_form_is_422_and_closes(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world)
    resp = await _post(world, client, number, b"not a form", "sp-none")
    _closes(resp, 422)


async def test_a_trickling_upload_is_408_and_closes(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2 MiB at once, then 1 KiB every 10 s on the upload's clock: under the minimum rate over the window."""
    from specivo.services import meeting_media_upload

    now = [5000.0]
    monkeypatch.setattr(meeting_media_upload, "_clock", lambda: now[0])
    boundary = "sp-close-boundary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="call.mp3"\r\n'
        "Content-Type: audio/mpeg\r\n\r\n"
    ).encode()

    async def body() -> AsyncIterator[bytes]:
        yield head
        yield samples.mp3(2 * 1024 * 1024)
        for _ in range(40):
            now[0] += 10
            yield b"\x00" * 1024
        yield f"\r\n--{boundary}--\r\n".encode()

    number = await _meeting(client, world)
    resp = await _post(world, client, number, body(), boundary)
    _closes(resp, 408, "request_timeout")


async def test_a_key_revoked_during_the_upload_is_401_and_closes(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recheck once the body is in refuses with the request start's status; the answer closes too."""
    from specivo.api.v1 import meeting_media as route

    receive = route.receive

    async def receive_then_revoke(request: Request, upload_dir_arg: Path, **kwargs: Any) -> object:
        received = await receive(request, upload_dir_arg, **kwargs)
        await db_session.execute(
            update(ApiKey).where(ApiKey.user_id == world.user("author").id).values(is_active=False)
        )
        await db_session.commit()
        return received

    number = await _meeting(client, world)
    monkeypatch.setattr(route, "receive", receive_then_revoke)
    _closes(await _upload(client, world, number), 401, "api_key_inactive")


async def test_refusals_on_other_routes_keep_the_connection(client: AsyncClient, world: World) -> None:
    """Only uploads close: a missing recording, or a delete refused on the same path, keep the connection."""
    number = await _meeting(client, world)
    stream = await call(client, world, "author", "GET", f"{world.base}{number}/media/stream/")
    assert stream.status_code == 404
    assert "connection" not in stream.headers
    delete = await call(client, world, "author", "DELETE", f"{world.base}{number}/media/")
    assert delete.status_code == 404
    assert "connection" not in delete.headers


async def test_the_path_without_its_slash_is_redirected_and_closes(client: AsyncClient, world: World) -> None:
    """The router redirects before reading the body: the client resends it on a new connection."""
    number = await _meeting(client, world)
    files = {"file": ("call.mp3", samples.mp3(), "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media", files=files)
    assert resp.status_code == 307, resp.text
    assert resp.headers.get_list("connection") == ["close"]


async def test_a_session_cookie_without_the_csrf_header_is_refused_before_the_body(
    client: AsyncClient, world: World
) -> None:
    """Any cookie value makes the CSRF check apply; the upload's body is never searched for a form token."""
    number = await _meeting(client, world)
    boundary = "sp-csrf-boundary"
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        yield f'--{boundary}\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\nx\r\n'.encode()
        for _ in range(50):
            sent += 1
            yield samples.mp3(64 * 1024)
        yield f"\r\n--{boundary}--\r\n".encode()

    resp = await client.post(
        f"{world.base}{number}/media/",
        content=body(),
        headers={"Cookie": "access_token=x; csrf_token=x", "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    _closes(resp, 403)
    assert sent == 0


async def test_a_trailing_newline_in_the_path_is_400_before_csrf_reads_the_body(
    client: AsyncClient, world: World
) -> None:
    """``.../media/%0A``: the router's ``$`` would accept it; it is refused before any matcher, body unread."""
    number = await _meeting(client, world)
    boundary = "sp-newline-boundary"
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        yield f'--{boundary}\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\nx\r\n'.encode()
        for _ in range(50):
            sent += 1
            yield samples.mp3(64 * 1024)
        yield f"\r\n--{boundary}--\r\n".encode()

    resp = await client.post(
        f"{world.base}{number}/media/%0A",
        content=body(),
        headers={"Cookie": "access_token=x; csrf_token=x", "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    _closes(resp, 400, "invalid_path")
    assert sent == 0
