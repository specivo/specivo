"""Parsing transcripts in a web process: off the event loop, one large file at a time, 503 when it waits too long.

Pure logic (no database). The parser is held with an event so the test
controls when a parse finishes; the parse itself is the real one.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable

import pytest

from specivo.conversations import transcripts
from specivo.conversations.services import transcript_parsing
from specivo.core.constants import TRANSCRIPT_LARGE_PARSE_BYTES
from specivo.core.exceptions import AppError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="function")]

SMALL = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAlex Kim: Hello.\n"
LARGE = SMALL + b"NOTE " + b"x" * TRANSCRIPT_LARGE_PARSE_BYTES + b"\n"


@pytest.fixture
def tracked(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, dict[str, int]]:
    """Parses block on the returned event (at most ten seconds), then run the real parser.

    ``stats`` records how many parses started, run at once and returned, so tests wait on those instead of sleeping.
    """
    release = threading.Event()
    stats = {"started": 0, "running": 0, "peak": 0, "returned": 0}
    lock = threading.Lock()
    real = transcripts.parse

    def parse(content: bytes, filename: str | None = None, fmt: str | None = None) -> transcripts.ParseResult:
        with lock:
            stats["started"] += 1
            stats["running"] += 1
            stats["peak"] = max(stats["peak"], stats["running"])
        try:
            release.wait(10)
            return real(content, filename, fmt)
        finally:
            with lock:
                stats["running"] -= 1
                stats["returned"] += 1

    monkeypatch.setattr(transcripts, "parse", parse)
    return release, stats


def _large_threads() -> int:
    return sum(1 for t in threading.enumerate() if t.name.startswith(transcript_parsing.LARGE_THREAD_PREFIX))


async def _until(condition: Callable[[], bool], seconds: float = 5.0) -> None:
    """Poll *condition* (set by another thread or task) until it holds; fail after *seconds*."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def _yield_to_loop(turns: int = 5) -> None:
    """Let ready tasks run: a few event loop turns, not a time to wait."""
    for _ in range(turns):
        await asyncio.sleep(0)


async def test_a_second_large_parse_waits_and_then_gets_503(
    tracked: tuple[threading.Event, dict[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    held, stats = tracked
    monkeypatch.setattr(transcript_parsing, "TRANSCRIPT_PARSE_WAIT_SECONDS", 0.2)
    first = asyncio.create_task(transcript_parsing.parse(LARGE, "a.vtt", None))
    await _until(lambda: stats["running"] == 1)

    with pytest.raises(AppError) as caught:
        await transcript_parsing.parse(LARGE, "b.vtt", None)
    assert (caught.value.status_code, caught.value.code) == (503, "transcript_busy")
    assert caught.value.headers == {"Retry-After": "10"}

    # Small files do not queue behind the large one, and the event loop stays free meanwhile.
    small = asyncio.create_task(transcript_parsing.parse(SMALL, "c.vtt", None))
    await _until(lambda: stats["running"] == 2)  # the small parse started although the large one still runs
    held.set()
    assert (await small).ok
    assert (await first).ok
    # The slot is free again.
    assert (await transcript_parsing.parse(LARGE, "d.vtt", None)).ok


async def test_a_queued_large_parse_runs_once_the_slot_is_free(
    tracked: tuple[threading.Event, dict[str, int]],
) -> None:
    release, stats = tracked
    first = asyncio.create_task(transcript_parsing.parse(LARGE, "a.vtt", None))
    await _until(lambda: stats["running"] == 1)  # the first parse holds the slot
    second = asyncio.create_task(transcript_parsing.parse(LARGE, "b.vtt", None))
    await _yield_to_loop()  # the second request reaches the slot and has to wait for it
    assert transcript_parsing.large_slots().locked()
    assert not first.done() and not second.done()
    assert stats["started"] == 1

    release.set()
    results = await asyncio.gather(first, second)
    assert all(r.ok for r in results)
    assert stats["started"] == 2 and stats["peak"] == 1  # one after the other, never together


async def test_a_cancelled_parse_keeps_its_slot_until_the_thread_returns(
    tracked: tuple[threading.Event, dict[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    release, stats = tracked
    monkeypatch.setattr(transcript_parsing, "TRANSCRIPT_PARSE_WAIT_SECONDS", 0.2)
    slots = transcript_parsing.large_slots()

    first = asyncio.create_task(transcript_parsing.parse(LARGE, "a.vtt", None))
    await _until(lambda: stats["running"] == 1)
    first.cancel()  # the client went away; its thread cannot be stopped
    with pytest.raises(asyncio.CancelledError):
        await first

    # The thread still runs, so the slot is still taken and a new large parse is refused.
    assert stats["running"] == 1 and slots.locked()
    with pytest.raises(AppError) as caught:
        await transcript_parsing.parse(LARGE, "b.vtt", None)
    assert caught.value.code == "transcript_busy"

    # A burst of requests dropped while they wait never starts another parse thread.
    burst = [asyncio.create_task(transcript_parsing.parse(LARGE, f"{i}.vtt", None)) for i in range(5)]
    await _yield_to_loop()  # every request of the burst is waiting for the slot
    for task in burst:
        task.cancel()
    await asyncio.gather(*burst, return_exceptions=True)
    assert stats["peak"] == 1
    assert _large_threads() <= transcript_parsing.TRANSCRIPT_LARGE_PARSE_SLOTS

    release.set()
    await _until(lambda: stats["returned"] == 1)
    await _until(lambda: not slots.locked())  # freed by the thread's completion, not by the cancel
    assert (await transcript_parsing.parse(LARGE, "c.vtt", None)).ok
    assert stats["peak"] == 1
