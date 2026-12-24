"""A recording response held to its send pace: ended when too slow or too old, its hold let go every time.

``SendPace`` is the download's wall-clock rule; ``StreamPace`` (playback)
counts only the time a send waits for the reader.

The response is driven as raw ASGI with a fake ``send``: each body chunk moves a
fake clock forward by a set step (the reader's speed), and a reader that stops
reading is a ``send`` that never returns. The watcher's interval is patched
down, so a stalled send is judged at once; nothing here waits for real time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from starlette.types import Message

from specivo.api import file_responses
from specivo.api.file_responses import HardenedFileResponse
from specivo.core.constants import MEETING_MEDIA_SEND_MAX_SECONDS
from specivo.core.exceptions import AppError
from specivo.services.meeting_media_pace import SendPace, StreamPace

pytestmark = pytest.mark.unit

CHUNK = HardenedFileResponse.chunk_size
KIB = 1024


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


class Reader:
    """The client side: reads a chunk every *step* seconds; after *slow_after* chunks every *slow_step*
    seconds instead, and after *stall_after* chunks not at all."""

    def __init__(
        self,
        clock: FakeClock,
        step: float,
        *,
        stall_after: int | None = None,
        slow_after: int | None = None,
        slow_step: float = 0.0,
    ) -> None:
        self.clock = clock
        self.step = step
        self.stall_after = stall_after
        self.slow_after = slow_after
        self.slow_step = slow_step
        self.chunks = 0
        self.body = bytearray()
        self.finished = False

    async def send(self, message: Message) -> None:
        if message["type"] != "http.response.body":
            return
        if self.stall_after is not None and self.chunks >= self.stall_after:
            self.clock.now += 120.0  # the reader is gone quiet: two windows pass
            await asyncio.Event().wait()
        self.chunks += 1
        slow = self.slow_after is not None and self.chunks > self.slow_after
        self.clock.now += self.slow_step if slow else self.step
        self.body += message.get("body", b"")
        self.finished = not message.get("more_body", False)


class PausingReader(Reader):
    """A player: reads *before* chunks at once, then stops reading for *pause* seconds while a send waits.

    The pause passes in two steps with a real moment between, so the watcher
    judges the send while it waits; *resume* says whether reading goes on after it.
    """

    def __init__(self, clock: FakeClock, *, before: int, pause: float, resume: bool) -> None:
        super().__init__(clock, step=0.01)
        self.before = before
        self.pause = pause
        self.resume = resume
        self.paused = False

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.body" and self.chunks == self.before and not self.paused:
            self.paused = True
            self.clock.now += self.pause - 2.0
            await asyncio.sleep(0.1)  # the watcher looks at the waiting send
            self.clock.now += 2.0
            await asyncio.sleep(0.1)
            if not self.resume:
                await asyncio.Event().wait()
        await super().send(message)


class Hold:
    """A stand-in for the stream slot: entered, left, and the pace it yields."""

    def __init__(self, pace: SendPace | StreamPace) -> None:
        self.pace = pace
        self.entered = False
        self.left = False

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[SendPace | StreamPace]:
        self.entered = True
        try:
            yield self.pace
        finally:
            self.left = True


@pytest.fixture(autouse=True)
def quick_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_responses, "BOUND_CHECK_SECONDS", 0.01)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=["2.3", "2.4"])
def spec(request: pytest.FixtureRequest) -> str:
    """The ASGI spec version: uvicorn reports 2.3, so Starlette also watches ``receive`` in a task group."""
    return str(request.param)


def _file(tmp_path: Path, chunks: int) -> Path:
    target = tmp_path / "recording.mp3"
    target.write_bytes(bytes(range(256)) * (chunks * CHUNK // 256))
    return target


async def _serve(path: Path, hold: Hold, reader: Reader, spec: str, *, rng: str | None = None) -> None:
    response = HardenedFileResponse(
        path, missing=AppError(code="not_found", message="none", status_code=404), media_type="audio/mpeg", hold=hold
    )
    headers = [(b"range", rng.encode())] if rng else []
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec},
        "http_version": "1.1",
        "method": "GET",
        "path": "/recording/",
        "headers": headers,
    }

    async def receive() -> Message:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(response(scope, receive, reader.send), timeout=10)


async def test_a_steady_reader_gets_the_whole_file(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 100)
    hold = Hold(SendPace(clock))
    reader = Reader(clock, step=2.0)  # 32 KiB/s for over three minutes
    await _serve(path, hold, reader, spec)
    assert reader.finished
    assert bytes(reader.body) == path.read_bytes()
    assert hold.entered and hold.left


async def test_a_reader_that_stops_reading_is_cut_off_and_its_hold_let_go(
    tmp_path: Path, clock: FakeClock, spec: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = _file(tmp_path, 20)
    hold = Hold(SendPace(clock))
    reader = Reader(clock, step=0.1, stall_after=3)
    with caplog.at_level(logging.INFO, logger=file_responses.__name__):
        await _serve(path, hold, reader, spec)
    assert not reader.finished
    assert len(reader.body) == 3 * CHUNK
    assert hold.left
    lines = [r.getMessage() for r in caplog.records if r.name == file_responses.__name__]
    assert len(lines) == 1
    assert "too_slow" in lines[0]


async def test_a_fast_start_then_a_trickle_is_cut_off(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 40)
    hold = Hold(SendPace(clock))
    # Ten chunks at once, then one chunk every 30 s (about 2 KiB/s).
    reader = Reader(clock, step=0.0, slow_after=10, slow_step=30.0)
    await _serve(path, hold, reader, spec)
    assert not reader.finished
    assert 10 * CHUNK < len(reader.body) < 40 * CHUNK
    assert hold.left


async def test_a_response_is_ended_at_its_maximum_lifetime(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 40)
    hold = Hold(SendPace(clock, max_seconds=100.0))
    reader = Reader(clock, step=5.0)  # 12.8 KiB/s: fast enough, but 40 chunks take 200 s
    await _serve(path, hold, reader, spec)
    assert not reader.finished
    assert len(reader.body) == 20 * CHUNK
    assert hold.left


async def test_a_small_range_request_is_never_judged(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 4)
    hold = Hold(SendPace(clock))
    reader = Reader(clock, step=600.0)  # however slow the reader, one chunk ends the answer
    await _serve(path, hold, reader, spec, rng="bytes=0-999")
    assert reader.finished
    assert bytes(reader.body) == path.read_bytes()[:1000]
    assert hold.left


async def test_a_failing_send_raises_as_it_is_and_lets_the_hold_go(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 4)
    hold = Hold(SendPace(clock))

    class Broken(Reader):
        async def send(self, message: Message) -> None:
            if message["type"] == "http.response.body":
                raise OSError("connection reset by peer")

    with pytest.raises(OSError, match="connection reset"):
        await _serve(path, hold, Broken(clock, step=0.0), spec)
    assert hold.left


def test_the_default_lifetime_is_six_hours() -> None:
    assert MEETING_MEDIA_SEND_MAX_SECONDS == 6 * 3600
    clock = FakeClock()
    pace = SendPace(clock)
    assert pace.max_seconds == MEETING_MEDIA_SEND_MAX_SECONDS
    for _ in range(int(MEETING_MEDIA_SEND_MAX_SECONDS) - 1):
        clock.now += 1.0
        pace.sent(64 * KIB)
    assert pace.ended() is None
    clock.now += 1.0
    assert pace.ended() == "too_long"


# ---------------------------------------------------------------------------
# The stream's pace: only the time a send waits for the reader counts
# ---------------------------------------------------------------------------


def _log_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == file_responses.__name__]


async def test_a_paused_player_is_cut_only_after_two_minutes(
    tmp_path: Path, clock: FakeClock, spec: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = _file(tmp_path, 20)
    hold = Hold(StreamPace(clock))
    reader = PausingReader(clock, before=10, pause=121.0, resume=False)
    with caplog.at_level(logging.INFO, logger=file_responses.__name__):
        await _serve(path, hold, reader, spec)
    assert not reader.finished
    assert len(reader.body) == 10 * CHUNK
    assert hold.left
    lines = _log_lines(caplog)
    assert len(lines) == 1
    assert "stalled" in lines[0]


async def test_a_player_paused_under_two_minutes_gets_the_whole_file(
    tmp_path: Path, clock: FakeClock, spec: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The same pause ends a download (a window without a byte), not a stream."""
    path = _file(tmp_path, 20)
    hold = Hold(StreamPace(clock))
    reader = PausingReader(clock, before=10, pause=110.0, resume=True)
    with caplog.at_level(logging.INFO, logger=file_responses.__name__):
        await _serve(path, hold, reader, spec)
    assert reader.finished
    assert bytes(reader.body) == path.read_bytes()
    assert _log_lines(caplog) == []

    download = Hold(SendPace(clock))
    paused = PausingReader(clock, before=10, pause=110.0, resume=True)
    await _serve(path, download, paused, spec)
    assert not paused.finished


async def test_a_trickling_stream_reader_is_cut(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 40)
    hold = Hold(StreamPace(clock))
    # Every chunk waits for the reader: one chunk every 15 s is about 4 KiB/s.
    reader = Reader(clock, step=0.0, slow_after=2, slow_step=15.0)
    await _serve(path, hold, reader, spec)
    assert not reader.finished
    assert 2 * CHUNK < len(reader.body) < 40 * CHUNK
    assert hold.left


async def test_a_fast_stream_reader_gets_the_whole_file(tmp_path: Path, clock: FakeClock, spec: str) -> None:
    path = _file(tmp_path, 100)
    hold = Hold(StreamPace(clock))
    reader = Reader(clock, step=0.5)  # 128 KiB/s
    await _serve(path, hold, reader, spec)
    assert reader.finished
    assert hold.left


async def test_a_reader_that_stops_before_the_last_chunk_is_cut(
    tmp_path: Path, clock: FakeClock, spec: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The final send is timed too: a reader cannot hold its slot by never taking the last chunk."""
    path = tmp_path / "recording.mp3"
    path.write_bytes(b"x" * (19 * CHUNK + 1000))  # the last message is the short final chunk
    hold = Hold(StreamPace(clock))
    reader = PausingReader(clock, before=19, pause=121.0, resume=False)
    with caplog.at_level(logging.INFO, logger=file_responses.__name__):
        await _serve(path, hold, reader, spec)
    assert not reader.finished
    assert len(reader.body) == 19 * CHUNK
    assert hold.left
    lines = _log_lines(caplog)
    assert len(lines) == 1
    assert "stalled" in lines[0]
