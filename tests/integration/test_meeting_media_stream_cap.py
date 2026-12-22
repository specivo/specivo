"""Open recording streams and downloads per user: ``MEETING_MEDIA_MAX_STREAMS_PER_USER``.

A ``GET`` of ``.../media/stream/`` or ``.../media/download/`` takes one of the
caller's stream slots (a Valkey lease, as uploads take theirs) before its
audit row and holds it while the response sends its body. These tests check
the 429 past the cap, that it writes no audit row, that another user is not
affected, that an agent counts against its person, and that the slot is
given back when the body completes, fails, or the client goes away mid-body.

httpx's ASGI transport reads a whole response before it returns, so a
response held open mid-body is driven here as raw ASGI (:class:`OpenResponse`):
the client stops reading after the first chunk, then either reads on, breaks,
or disconnects (``http.disconnect``).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Message

from specivo.core.config import get_settings
from specivo.core.redis import get_redis
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service, meeting_media_limits, meeting_media_probe
from specivo.services.meeting_media_limits import (
    STREAMS_BUSY_RETRY_AFTER_SECONDS,
    UNHELD_SECONDS,
    stream_slot,
    take_stream_slot,
)
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CAP = 10
#: Several Starlette chunks (64 KiB each), so a response can be stopped mid-body.
CONTENT = samples.mp3(512 * 1024)
MEDIA_EVENTS = ("meeting_media_played", "meeting_media_downloaded")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    await forget_audit_throttle()
    return await build_world(db_session, "MSC")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return target


@pytest.fixture
def cap(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(get_settings(), "meeting_media_max_streams_per_user", CAP)
    return CAP


async def _meeting(client: AsyncClient, world: World) -> int:
    number = int((await create_meeting(client, world))["number"])
    files = {"file": ("board call.mp3", CONTENT, "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    return number


def _stream(world: World, number: int) -> str:
    return f"{world.base}{number}/media/stream/"


def _download(world: World, number: int) -> str:
    return f"{world.base}{number}/media/download/"


async def _get(client: AsyncClient, world: World, who: str, path: str, *, rng: str | None = None) -> Response:
    headers = {"Authorization": f"Bearer {world.keys[who]}"}
    if rng is not None:
        headers["Range"] = rng
    return await client.get(path, headers=headers)


def _remove_files(root: Path) -> None:
    for stored in root.rglob("*"):
        if stored.is_file():
            stored.unlink()


async def _leases(user_id: int) -> int:
    return int(await (await get_redis()).zcard(f"meeting-media:streams:{user_id}"))


async def _media_rows(db: AsyncSession) -> int:
    stmt = select(func.count()).select_from(SecurityAuditLog).where(SecurityAuditLog.event_type.in_(MEDIA_EVENTS))
    return int(await db.scalar(only_own_audit_rows(stmt)) or 0)


def _busy(resp: Response) -> None:
    assert resp.status_code == 429, resp.text
    assert resp.json()["errors"][0]["code"] == "media_streams_busy", resp.text
    assert resp.headers["retry-after"] == str(STREAMS_BUSY_RETRY_AFTER_SECONDS)


async def _fill(stack: AsyncExitStack, user_id: int, count: int) -> None:
    for _ in range(count):
        await stack.enter_async_context(stream_slot(user_id))


class OpenResponse:
    """One ``GET`` driven as raw ASGI, whose client stops reading after the first body chunk.

    Then :meth:`read_on` reads the rest, :meth:`disconnect` sends
    ``http.disconnect`` while the server is still sending, and :meth:`break_pipe`
    makes the next send fail as a reset connection would.
    """

    def __init__(self, client: AsyncClient, path: str, key: str, method: str = "GET") -> None:
        transport = client._transport
        assert isinstance(transport, ASGITransport)
        self._app = transport.app
        self._scope: dict[str, Any] = {
            "type": "http",
            # As uvicorn reports it: Starlette then watches ``receive`` for ``http.disconnect`` while it sends.
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"test"), (b"authorization", f"Bearer {key}".encode())],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
            "state": {},  # as uvicorn gives it: one dict per request, shared by every copy of the scope
        }
        self.messages: list[Message] = []
        self._first_chunk = asyncio.Event()
        self._reading = asyncio.Event()
        self._gone = asyncio.Event()
        self._broken = False
        self._requested = False
        self.task: asyncio.Task[None] | None = None

    async def _receive(self) -> Message:
        if not self._requested:
            self._requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self._gone.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: Message) -> None:
        if self._broken:
            raise OSError("connection reset by peer")
        self.messages.append(message)
        if message["type"] == "http.response.body":
            self._first_chunk.set()
            await self._reading.wait()

    async def _run(self) -> None:
        await self._app(self._scope, self._receive, self._send)

    async def start(self) -> OpenResponse:
        """Run the request until the first body chunk is sent (or the answer ends without a body)."""
        self.task = asyncio.create_task(self._run())
        first = asyncio.create_task(self._first_chunk.wait())
        await asyncio.wait([self.task, first], timeout=10, return_when=asyncio.FIRST_COMPLETED)
        first.cancel()
        assert self.messages, "the response sent nothing"
        return self

    @property
    def scope(self) -> dict[str, Any]:
        return self._scope

    @property
    def status(self) -> int:
        return int(self.messages[0]["status"])

    async def _ended(self) -> None:
        assert self.task is not None
        await asyncio.wait_for(asyncio.shield(self.task), timeout=10)

    async def wait_ended(self) -> None:
        """Wait for the server to end the answer by itself, the client still not reading."""
        await self._ended()

    async def read_on(self) -> bytes:
        self._reading.set()
        await self._ended()
        return b"".join(m.get("body", b"") for m in self.messages if m["type"] == "http.response.body")

    async def disconnect(self) -> None:
        self._gone.set()
        await self._ended()

    async def break_pipe(self) -> None:
        self._broken = True
        self._reading.set()
        with pytest.raises(OSError, match="connection reset"):
            await self._ended()


# ---------------------------------------------------------------------------
# The cap
# ---------------------------------------------------------------------------


async def test_the_eleventh_open_stream_is_429_unaudited_and_another_user_is_unaffected(
    client: AsyncClient, world: World, upload_dir: Path, cap: int, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _stream(world, number), world.keys["author"]).start()
    assert opened.status == 200
    assert await _leases(author) == 1
    async with AsyncExitStack() as stack:
        await _fill(stack, author, cap - 1)
        rows = await _media_rows(db_session)
        await forget_audit_throttle()  # a row would be written again, were the refusal audited
        _busy(await call(client, world, "author", "GET", _stream(world, number)))
        _busy(await call(client, world, "author", "GET", _download(world, number)))
        _busy(await _get(client, world, "author", _stream(world, number), rng="bytes=0-1"))
        assert await _media_rows(db_session) == rows
        assert await _leases(author) == cap

        # A HEAD sends no body and takes no slot: it passes although the author is at the cap.
        head = await call(client, world, "author", "HEAD", _stream(world, number))
        assert head.status_code == 200

        other = await call(client, world, "member", "GET", _stream(world, number))
        assert other.status_code == 200, other.text
        assert other.content == CONTENT
        assert await _leases(world.user("member").id) == 0
    assert await opened.read_on() == CONTENT
    assert await _leases(author) == 0
    assert (await call(client, world, "author", "GET", _download(world, number))).status_code == 200


async def test_the_slot_is_freed_when_the_body_completes(
    client: AsyncClient, world: World, upload_dir: Path, cap: int
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    for path, rng in ((_stream(world, number), None), (_stream(world, number), "bytes=100-199")):
        resp = await _get(client, world, "author", path, rng=rng)
        assert resp.status_code in (200, 206), resp.text
        assert await _leases(author) == 0
    # Sequential requests never pile up: many more than the cap all pass.
    for _ in range(cap + 2):
        assert (await call(client, world, "author", "GET", _download(world, number))).status_code == 200
    assert await _leases(author) == 0


async def test_the_slot_is_freed_when_the_client_disconnects_mid_body(
    client: AsyncClient, world: World, upload_dir: Path, cap: int
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _download(world, number), world.keys["author"]).start()
    assert opened.status == 200
    assert await _leases(author) == 1
    await opened.disconnect()
    assert await _leases(author) == 0
    sent = b"".join(m.get("body", b"") for m in opened.messages if m["type"] == "http.response.body")
    assert len(sent) < len(CONTENT)


async def test_the_slot_is_freed_when_sending_fails(
    client: AsyncClient, world: World, upload_dir: Path, cap: int
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _stream(world, number), world.keys["author"]).start()
    assert await _leases(author) == 1
    await opened.break_pipe()
    assert await _leases(author) == 0


async def test_the_slot_is_freed_when_the_audit_write_fails(
    client: AsyncClient, world: World, upload_dir: Path, cap: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import meeting_media_files

    number = await _meeting(client, world)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit failed")

    monkeypatch.setattr(meeting_media_files, "_audit", broken)
    with pytest.raises(RuntimeError, match="audit failed"):
        await call(client, world, "author", "GET", _stream(world, number))
    assert await _leases(world.user("author").id) == 0


async def test_answers_without_a_body_give_the_slot_back(
    client: AsyncClient, world: World, upload_dir: Path, cap: int
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    outside = await _get(client, world, "author", _stream(world, number), rng=f"bytes={len(CONTENT) + 10}-")
    assert outside.status_code == 416
    assert await _leases(author) == 0
    _remove_files(upload_dir)
    # A file gone from disk is the same 404 as no recording, and holds no slot.
    assert (await _get(client, world, "author", _download(world, number))).status_code == 404
    assert await _leases(author) == 0


async def test_a_slot_taken_but_never_held_lapses_soon(world: World, cap: int) -> None:
    author = world.user("author")
    redis = await get_redis()
    key = f"meeting-media:streams:{author.id}"
    lease = await take_stream_slot(author)
    now = int((await redis.time())[0])
    expires = float(await redis.zscore(key, lease.lease) or 0)
    assert now < expires <= now + UNHELD_SECONDS
    async with lease.held():
        # Held: renewed to the full lease at once.
        assert float(await redis.zscore(key, lease.lease) or 0) > now + UNHELD_SECONDS
    assert await _leases(author.id) == 0


async def test_a_lost_lease_is_reported_once(
    cap: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(meeting_media_limits, "RENEW_SECONDS", 0.05)
    redis = await get_redis()
    with caplog.at_level(logging.WARNING, logger=meeting_media_limits.__name__):
        async with stream_slot(22):
            await redis.delete("meeting-media:streams:22")  # as after a Valkey restart
            await asyncio.sleep(0.4)
    assert len([r for r in caplog.records if "lost its lease" in r.getMessage()]) == 1


async def test_a_running_response_renews_its_slot(
    client: AsyncClient, world: World, upload_dir: Path, cap: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(meeting_media_limits, "RENEW_SECONDS", 0.05)
    monkeypatch.setattr(meeting_media_limits, "LEASE_SECONDS", 1000)
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _stream(world, number), world.keys["author"]).start()
    redis = await get_redis()
    key = f"meeting-media:streams:{author}"
    lease = str((await redis.zrange(key, 0, -1))[0])
    await redis.zadd(key, {lease: 0}, xx=True)  # as if it were about to expire
    await asyncio.sleep(0.3)
    assert float(await redis.zscore(key, lease) or 0) > 1000
    await opened.read_on()
    assert await _leases(author) == 0


async def test_a_reader_that_stops_reading_is_cut_off_and_frees_its_slot(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    cap: int,
    monkeypatch: pytest.MonkeyPatch,
    db_session: AsyncSession,
) -> None:
    """The send pace (``meeting_media_pace.SendPace``) ends a stalled response; its slot goes back, no audit row."""
    from specivo.api import file_responses
    from specivo.services import meeting_media_files
    from specivo.services.meeting_media_pace import SendPace

    now = [1000.0]
    monkeypatch.setattr(meeting_media_files, "SendPace", lambda: SendPace(lambda: now[0]))
    monkeypatch.setattr(file_responses, "BOUND_CHECK_SECONDS", 0.01)
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _download(world, number), world.keys["author"]).start()
    assert opened.status == 200
    assert await _leases(author) == 1
    rows = await _media_rows(db_session)
    now[0] += 61.0  # one chunk in the first minute: far below the minimum rate
    await opened.wait_ended()
    assert await _leases(author) == 0
    assert await _media_rows(db_session) == rows
    sent = b"".join(m.get("body", b"") for m in opened.messages if m["type"] == "http.response.body")
    assert 0 < len(sent) < len(CONTENT)
    assert opened.messages[-1].get("more_body") is True  # cut, never completed


async def test_a_paused_player_is_cut_off_only_after_its_send_waited_two_minutes(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    cap: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream counts only the time a send waits (``meeting_media_pace.StreamPace``), unlike the download."""
    from specivo.api import file_responses
    from specivo.core.http_protocol import was_cut
    from specivo.services import meeting_media_files
    from specivo.services.meeting_media_pace import StreamPace

    now = [1000.0]
    monkeypatch.setattr(meeting_media_files, "StreamPace", lambda: StreamPace(lambda: now[0]))
    monkeypatch.setattr(file_responses, "BOUND_CHECK_SECONDS", 0.01)
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _stream(world, number), world.keys["author"]).start()
    assert opened.status == 200
    now[0] += 119.0  # past the download's window, but one send has waited less than two minutes
    await asyncio.sleep(0.1)
    assert opened.task is not None and not opened.task.done()
    assert await _leases(author) == 1
    now[0] += 2.0
    await opened.wait_ended()
    assert await _leases(author) == 0
    assert opened.messages[-1].get("more_body") is True  # cut, never completed
    # Through every middleware, the server's protocol learns the cut was on purpose (INFO, not ERROR).
    assert was_cut(opened.scope)


# ---------------------------------------------------------------------------
# Whose allowance
# ---------------------------------------------------------------------------


async def test_an_agent_counts_against_the_person_it_acts_for(
    client: AsyncClient, world: World, upload_dir: Path, cap: int
) -> None:
    number = await _meeting(client, world)
    member = world.user("member").id
    agent = world.user("agent").id
    opened = await OpenResponse(client, _stream(world, number), world.keys["agent"]).start()
    assert opened.status == 200
    assert await _leases(member) == 1
    assert await _leases(agent) == 0
    async with AsyncExitStack() as stack:
        await _fill(stack, member, cap - 1)
        _busy(await call(client, world, "agent", "GET", _stream(world, number)))
        _busy(await call(client, world, "member", "GET", _download(world, number)))
    await opened.read_on()
    assert await _leases(member) == 0
    assert (await call(client, world, "agent", "GET", _stream(world, number))).status_code == 200


async def test_anonymous_requests_are_refused_before_any_slot(
    client: AsyncClient, world: World, upload_dir: Path, cap: int
) -> None:
    number = await _meeting(client, world)
    for path in (_stream(world, number), _download(world, number)):
        assert (await client.get(path)).status_code == 401


# ---------------------------------------------------------------------------
# Off, and Valkey down
# ---------------------------------------------------------------------------


async def test_zero_turns_the_cap_off(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_streams_per_user", 0)
    number = await _meeting(client, world)
    author = world.user("author").id
    opened = await OpenResponse(client, _stream(world, number), world.keys["author"]).start()
    assert await _leases(author) == 0
    assert (await call(client, world, "author", "GET", _stream(world, number))).status_code == 200
    assert await opened.read_on() == CONTENT


async def test_valkey_down_allows_the_stream(
    client: AsyncClient, world: World, upload_dir: Path, cap: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)

    async def down() -> None:
        raise RedisConnectionError("Valkey is down")

    monkeypatch.setattr(meeting_media_limits, "get_redis", down)
    resp = await call(client, world, "author", "GET", _stream(world, number))
    assert resp.status_code == 200, resp.text
    assert resp.content == CONTENT


async def test_streams_and_uploads_are_counted_apart(cap: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads", 1)
    async with AsyncExitStack() as stack:
        await _fill(stack, 21, cap)
        async with meeting_media_limits.upload_slot(21):
            assert await _leases(21) == cap
