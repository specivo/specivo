"""Meeting media bounds beyond one file, over REST: the project quota, uploads per user, free space.

Runs with the attachments directory in a temporary directory, so every test
asserts what is on disk after the request: a refusal leaves no ``.part``
file and no stored file. The quota is counted from the attachment rows, so
a test fills most of a 1 GB quota with a recording row whose file was never
written (the sum reads ``filesize`` only). The concurrent cap uses the test
Valkey; the race of two uploads to one project is in
``test_meeting_media_quota_race`` (serial: it needs two real connections).
"""

from __future__ import annotations

from collections import namedtuple
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.core.redis import get_redis
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.meeting import Meeting
from specivo.services import attachment_service, meeting_media_limits
from specivo.services.meeting_media_limits import GB, upload_slot
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

Usage = namedtuple("Usage", "total used free")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MML")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Each bound off unless a test turns it on (the defaults would depend on the test machine's disk)."""
    values = {
        "meeting_media_project_quota_gb": 0,
        "meeting_media_max_concurrent_uploads": 0,
        "meeting_media_max_concurrent_uploads_total": 0,
        "meeting_media_min_free_gb": 0,
    }
    for name, value in values.items():
        monkeypatch.setattr(get_settings(), name, value)
    return values


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def _meeting(client: AsyncClient, world: World, who: str = "author", **fields: object) -> int:
    return int((await create_meeting(client, world, who, **fields))["number"])


async def _upload(client: AsyncClient, world: World, number: int, content: bytes, who: str = "author") -> Response:
    files = {"file": ("call.mp3", content, "audio/mpeg")}
    return await call(client, world, who, "POST", f"{world.base}{number}/media/", files=files)


async def _fill(db: AsyncSession, world: World, number: int, size: int) -> None:
    """Give meeting *number* a recording row of *size* bytes (no file: the quota reads the rows)."""
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    attachment = Attachment(
        container_type=MEETING_CONTAINER,
        container_id=meeting.id,
        filename="old.mp3",
        disk_filename=f"meeting-media/filler-{meeting.id}.mp3",
        content_type="audio/mpeg",
        filesize=size,
        author_id=world.user("author").id,
    )
    db.add(attachment)
    await db.flush()
    meeting.media_attachment_id = attachment.id
    await db.commit()


def _refused(resp: Response, status: int, code: str) -> None:
    assert resp.status_code == status, resp.text
    assert resp.json()["errors"][0]["code"] == code, resp.text


# ---------------------------------------------------------------------------
# Project quota
# ---------------------------------------------------------------------------


@pytest.fixture
async def one_gb(
    client: AsyncClient, world: World, db_session: AsyncSession, limits: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> int:
    """A 1 GB quota with all but 5000 bytes taken by a meeting the uploader may not open; the room left."""
    monkeypatch.setattr(get_settings(), "meeting_media_project_quota_gb", 1)
    people = [{"user_id": world.user("participant").id}]
    hidden = await _meeting(
        client, world, title="Board call", visibility="participants", participants=people, who="admin"
    )
    await _fill(db_session, world, hidden, GB - 5000)
    return 5000


@pytest.mark.parametrize(("size", "status"), [(4999, 201), (5000, 201), (5001, 413)])
async def test_the_quota_boundary_counts_every_meeting_of_the_project(
    client: AsyncClient, world: World, upload_dir: Path, one_gb: int, size: int, status: int
) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, number, samples.mp3(size))
    assert resp.status_code == status, resp.text
    if status == 413:
        _refused(resp, 413, "media_quota_exceeded")
        assert _files(upload_dir) == []
    else:
        assert len(_files(upload_dir)) == 1


async def test_a_full_project_is_refused_before_the_body_and_without_content_length(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, one_gb: int
) -> None:
    number = await _meeting(client, world)
    other = await _meeting(client, world, title="Retro")
    await _fill(db_session, world, other, one_gb)  # the project is now exactly at its quota

    sent = 0
    boundary = "sp-limits-boundary"

    async def body() -> Any:
        nonlocal sent
        yield f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.mp3"\r\n\r\n'.encode()
        for _ in range(50):
            sent += 1
            yield samples.mp3(1024)
        yield f"\r\n--{boundary}--\r\n".encode()

    resp = await client.post(
        f"{world.base}{number}/media/",
        content=body(),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {world.keys['author']}",
        },
    )
    _refused(resp, 413, "media_quota_exceeded")
    assert sent < 50
    assert _files(upload_dir) == []


async def test_a_declared_body_past_the_room_is_refused_before_it_is_read(
    client: AsyncClient, world: World, upload_dir: Path, one_gb: int
) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, number, samples.mp3(200 * 1024))
    _refused(resp, 413, "media_quota_exceeded")
    assert _files(upload_dir) == []


async def test_a_replacement_counts_the_old_recording_as_freed(
    client: AsyncClient, world: World, upload_dir: Path, one_gb: int
) -> None:
    number = await _meeting(client, world)
    assert (await _upload(client, world, number, samples.mp3(one_gb))).status_code == 201
    # The project is at its quota: the same size again replaces the old file, one byte more does not.
    again = await _upload(client, world, number, samples.mp3(one_gb))
    assert again.status_code == 201, again.text
    kept = _files(upload_dir)
    assert len(kept) == 1
    _refused(await _upload(client, world, number, samples.mp3(one_gb + 1)), 413, "media_quota_exceeded")
    assert _files(upload_dir) == kept


async def test_a_declared_body_over_the_file_limit_is_media_too_large_first(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    one_gb: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_size_mb", 1)
    monkeypatch.setattr(get_settings(), "meeting_media_min_free_gb", 2)
    asked = _disk(monkeypatch, 0)  # no room for anything, and no quota room for 2 MiB either
    number = await _meeting(client, world)
    _refused(await _upload(client, world, number, samples.mp3(2 * 1024 * 1024)), 413, "media_too_large")
    assert asked == []
    assert _files(upload_dir) == []


async def test_zero_turns_the_quota_off(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, limits: dict[str, int]
) -> None:
    other = await _meeting(client, world, title="Retro")
    await _fill(db_session, world, other, 50 * GB)
    number = await _meeting(client, world)
    assert (await _upload(client, world, number, samples.mp3())).status_code == 201


# ---------------------------------------------------------------------------
# Uploads per user
# ---------------------------------------------------------------------------


@pytest.fixture
def cap_of_two(limits: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads", 2)
    return 2


async def _leases(user_id: int) -> int:
    return int(await (await get_redis()).zcard(f"meeting-media:uploads:{user_id}"))


async def test_one_upload_past_the_cap_is_429_and_another_user_is_unaffected(
    client: AsyncClient, world: World, upload_dir: Path, cap_of_two: int
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    async with upload_slot(author), upload_slot(author):
        resp = await _upload(client, world, number, samples.mp3())
        _refused(resp, 429, "media_uploads_busy")
        assert resp.headers["retry-after"] == str(meeting_media_limits.BUSY_RETRY_AFTER_SECONDS)
        assert _files(upload_dir) == []
        assert await _leases(author) == 2
        other = await _upload(client, world, number, samples.mp3(), who="admin")
        assert other.status_code == 201, other.text
    assert await _leases(author) == 0


async def test_the_slot_is_freed_after_success_refusal_and_failure(
    client: AsyncClient, world: World, upload_dir: Path, cap_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    assert (await _upload(client, world, number, samples.mp3())).status_code == 201
    assert await _leases(author) == 0
    assert (await _upload(client, world, number, samples.pdf())).status_code == 415
    assert await _leases(author) == 0

    from specivo.services import meeting_media_service

    async def broken(*_args: object) -> None:
        raise RuntimeError("hook failed")

    monkeypatch.setattr(meeting_media_service, "media_stored", broken)
    with pytest.raises(RuntimeError, match="hook failed"):
        await _upload(client, world, number, samples.wav())
    assert await _leases(author) == 0


async def test_slots_in_the_service(cap_of_two: int) -> None:
    async with upload_slot(7), upload_slot(7):
        with pytest.raises(AppError) as refused:
            async with upload_slot(7):
                pass
        assert refused.value.status_code == 429
        async with upload_slot(8):
            assert await _leases(8) == 1
    with pytest.raises(ValueError, match="boom"):
        async with upload_slot(7):
            raise ValueError("boom")
    assert await _leases(7) == 0


async def test_an_expired_lease_frees_its_slot(cap_of_two: int, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = await get_redis()
    key = "meeting-media:uploads:9"
    now = int((await redis.time())[0])
    await redis.zadd(key, {"crashed-a": now - 1, "crashed-b": now - 1})
    async with upload_slot(9):
        assert await _leases(9) == 1


async def test_a_running_upload_renews_its_lease(cap_of_two: int, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    monkeypatch.setattr(meeting_media_limits, "RENEW_SECONDS", 0.05)
    monkeypatch.setattr(meeting_media_limits, "LEASE_SECONDS", 1000)
    redis = await get_redis()
    key = "meeting-media:uploads:10"
    async with upload_slot(10):
        lease = str((await redis.zrange(key, 0, -1))[0])
        await redis.zadd(key, {lease: 0}, xx=True)  # as if it were about to expire
        await asyncio.sleep(0.3)
        assert float(await redis.zscore(key, lease) or 0) > 1000


async def test_valkey_down_allows_the_upload(
    client: AsyncClient, world: World, upload_dir: Path, cap_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down() -> None:
        raise RedisConnectionError("Valkey is down")

    monkeypatch.setattr(meeting_media_limits, "get_redis", down)
    number = await _meeting(client, world)
    resp = await _upload(client, world, number, samples.mp3())
    assert resp.status_code == 201, resp.text


async def test_a_full_valkey_pool_is_503(
    client: AsyncClient, world: World, upload_dir: Path, cap_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import MaxConnectionsError

    async def busy() -> None:
        raise MaxConnectionsError("No Redis connection free in time")

    monkeypatch.setattr(meeting_media_limits, "get_redis", busy)
    number = await _meeting(client, world)
    _refused(await _upload(client, world, number, samples.mp3()), 503, "service_busy")
    assert _files(upload_dir) == []


async def test_zero_turns_the_cap_off(
    client: AsyncClient, world: World, upload_dir: Path, limits: dict[str, int]
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    async with upload_slot(author):
        assert await _leases(author) == 0
        assert (await _upload(client, world, number, samples.mp3())).status_code == 201


# ---------------------------------------------------------------------------
# Free space
# ---------------------------------------------------------------------------


def _disk(monkeypatch: pytest.MonkeyPatch, *free: int) -> list[Path]:
    """``shutil.disk_usage`` answering *free* bytes, one value per call (the last one repeats); the paths asked."""
    asked: list[Path] = []
    answers = list(free)

    def usage(path: Path) -> Usage:
        asked.append(Path(path))
        value = answers.pop(0) if len(answers) > 1 else answers[0]
        return Usage(100 * GB, 100 * GB - value, value)

    monkeypatch.setattr(meeting_media_limits.shutil, "disk_usage", usage)
    return asked


@pytest.fixture
def reserve_of_two(limits: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(get_settings(), "meeting_media_min_free_gb", 2)
    return 2 * GB


async def test_below_the_reserve_is_507(
    client: AsyncClient, world: World, upload_dir: Path, reserve_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    asked = _disk(monkeypatch, reserve_of_two - 1)
    _refused(await _upload(client, world, number, samples.mp3()), 507, "insufficient_storage")
    assert _files(upload_dir) == []
    # The attachments directory does not exist yet: its nearest existing parent is asked.
    assert asked and upload_dir.is_relative_to(asked[0])


async def test_the_declared_size_counts_against_the_reserve(
    client: AsyncClient, world: World, upload_dir: Path, reserve_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    content = samples.mp3(100 * 1024)
    _disk(monkeypatch, reserve_of_two + 50 * 1024)
    _refused(await _upload(client, world, number, content), 507, "insufficient_storage")
    assert _files(upload_dir) == []
    _disk(monkeypatch, reserve_of_two + 200 * 1024)
    assert (await _upload(client, world, number, content)).status_code == 201


async def test_space_is_checked_again_once_the_file_is_on_disk(
    client: AsyncClient, world: World, upload_dir: Path, reserve_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    # Before the body, after its one batch, then with the file on disk.
    asked = _disk(monkeypatch, 10 * GB, 10 * GB, reserve_of_two - 1)
    _refused(await _upload(client, world, number, samples.mp3()), 507, "insufficient_storage")
    assert _files(upload_dir) == []
    assert len(asked) == 3


async def _chunked(
    client: AsyncClient, world: World, number: int, pieces: int, piece: bytes
) -> tuple[Response, list[int]]:
    """Upload *pieces* copies of *piece* as one file, chunked (no ``Content-Length``); the pieces sent."""
    sent = [0]
    boundary = "sp-space-boundary"

    async def body() -> Any:
        yield f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.mp3"\r\n\r\n'.encode()
        for _ in range(pieces):
            sent[0] += 1
            yield piece
        yield f"\r\n--{boundary}--\r\n".encode()

    resp = await client.post(
        f"{world.base}{number}/media/",
        content=body(),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {world.keys['author']}",
        },
    )
    return resp, sent


async def test_without_content_length_the_largest_body_counts_against_the_reserve(
    client: AsyncClient, world: World, upload_dir: Path, reserve_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    # Room for this small file, not for the largest one an upload may send (500 MB by default).
    _disk(monkeypatch, reserve_of_two + 10 * 1024 * 1024)
    resp, sent = await _chunked(client, world, number, 8, samples.mp3(64 * 1024))
    _refused(resp, 507, "insufficient_storage")
    assert sent[0] < 8
    assert _files(upload_dir) == []


async def test_space_falling_while_the_body_is_written_is_507(
    client: AsyncClient, world: World, upload_dir: Path, reserve_of_two: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    # Before the body and after the first batch there is room; then the volume fills up.
    asked = _disk(monkeypatch, 10 * GB, 10 * GB, reserve_of_two - 1)
    resp, sent = await _chunked(client, world, number, 32, samples.mp3(256 * 1024))
    _refused(resp, 507, "insufficient_storage")
    assert len(asked) == 3
    assert sent[0] < 32
    assert _files(upload_dir) == []


async def test_zero_turns_the_space_check_off(
    client: AsyncClient, world: World, upload_dir: Path, limits: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    asked = _disk(monkeypatch, 0)
    assert (await _upload(client, world, number, samples.mp3())).status_code == 201
    assert asked == []


# ---------------------------------------------------------------------------
# Upload pace: the rate over a sliding window and the deadline
# ---------------------------------------------------------------------------

_BOUNDARY = "pace-boundary"
_HEAD = (
    f"--{_BOUNDARY}\r\n"
    'Content-Disposition: form-data; name="file"; filename="call.mp3"\r\n'
    "Content-Type: audio/mpeg\r\n\r\n"
).encode()
_END = f"\r\n--{_BOUNDARY}--\r\n".encode()


class _Clock:
    """The upload's monotonic clock, moved by the body as each chunk 'arrives'."""

    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    from specivo.services import meeting_media_upload

    fake = _Clock()
    monkeypatch.setattr(meeting_media_upload, "_clock", fake)
    return fake


async def _paced_upload(
    client: AsyncClient, world: World, number: int, clock: _Clock, plan: list[tuple[float, bytes]], seen: list[int]
) -> Response:
    """POST a multipart body whose pieces arrive at the given seconds; *seen* gets the user's leases meanwhile."""
    author = world.user("author").id

    async def body() -> AsyncIterator[bytes]:
        start = clock.now
        for second, piece in plan:
            clock.now = start + second
            seen.append(await _leases(author))
            yield piece

    headers = {
        "Authorization": f"Bearer {world.keys['author']}",
        "Content-Type": f"multipart/form-data; boundary={_BOUNDARY}",
    }
    return await client.post(f"{world.base}{number}/media/", content=body(), headers=headers)


async def test_a_fast_start_then_a_trickle_is_408_and_frees_the_slot(
    client: AsyncClient, world: World, upload_dir: Path, cap_of_two: int, clock: _Clock
) -> None:
    """2 MiB in the first second, then 1 KiB every 10 s: its average stays above 8 KiB/s, its last minute does not."""
    number = await _meeting(client, world)
    plan = [(0.0, _HEAD), (1.0, samples.mp3(2 * 1024 * 1024))]
    plan += [(1.0 + 10 * i, b"\x00" * 1024) for i in range(1, 30)]
    plan.append((400.0, _END))
    seen: list[int] = []
    resp = await _paced_upload(client, world, number, clock, plan, seen)
    _refused(resp, 408, "request_timeout")
    assert 1 in seen  # the upload held a slot while it ran
    assert len(seen) < len(plan)  # refused before the body ended
    assert _files(upload_dir) == []
    assert await _leases(world.user("author").id) == 0
    meeting = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    assert meeting["media"] is None


async def test_a_steady_slow_upload_is_stored(
    client: AsyncClient, world: World, upload_dir: Path, cap_of_two: int, clock: _Clock
) -> None:
    """About 9 KiB/s for three minutes: slow, but never under the minimum over any window."""
    number = await _meeting(client, world)
    content = samples.mp3(180 * 9 * 1024)
    step = 9 * 1024
    plan = [(0.0, _HEAD)] + [(1.0 + i // step, content[i : i + step]) for i in range(0, len(content), step)]
    plan.append((plan[-1][0] + 1, _END))
    resp = await _paced_upload(client, world, number, clock, plan, [])
    assert resp.status_code == 201, resp.text
    assert len(_files(upload_dir)) == 1
    assert await _leases(world.user("author").id) == 0


async def test_an_upload_past_its_deadline_is_408_and_frees_the_slot(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    cap_of_two: int,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """16 KiB/s keeps every window, but with a 100 MB limit the upload gets the 10-minute minimum and no more."""
    from specivo.services.meeting_media_pace import deadline_seconds
    from specivo.services.meeting_media_upload import file_limit

    monkeypatch.setattr(get_settings(), "meeting_media_max_size_mb", 100)
    deadline = deadline_seconds(file_limit() + 64 * 1024)
    assert deadline == 600
    number = await _meeting(client, world)
    chunk = 64 * 1024
    plan = [(0.0, _HEAD), (1.0, samples.mp3(chunk))]
    plan += [(1.0 + 4 * i, b"\x00" * chunk) for i in range(1, int(deadline // 4) + 10)]
    plan.append((plan[-1][0] + 1, _END))
    seen: list[int] = []
    resp = await _paced_upload(client, world, number, clock, plan, seen)
    _refused(resp, 408, "request_timeout")
    assert clock.now - 5000.0 == pytest.approx(deadline, abs=4.0)
    assert _files(upload_dir) == []
    assert await _leases(world.user("author").id) == 0
