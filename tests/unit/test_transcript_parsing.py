"""Parsing transcripts in a web process: off the event loop, one large file at a time, 503 when it waits too long.

Pure logic (no database). The parser is held with an event so the test
controls when a parse finishes; the parse itself is the real one.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from specivo.core.constants import TRANSCRIPT_LARGE_PARSE_BYTES
from specivo.core.exceptions import AppError
from specivo.services import transcript_parsing, transcripts

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="function")]

SMALL = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAlex Kim: Hello.\n"
LARGE = SMALL + b"NOTE " + b"x" * TRANSCRIPT_LARGE_PARSE_BYTES + b"\n"


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Parses wait for the returned event (at most five seconds), then run the real parser."""
    release = threading.Event()
    real = transcripts.parse

    def parse(content: bytes, filename: str | None = None, fmt: str | None = None) -> transcripts.ParseResult:
        release.wait(5)
        return real(content, filename, fmt)

    monkeypatch.setattr(transcripts, "parse", parse)
    return release


async def test_a_second_large_parse_waits_and_then_gets_503(
    held: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcript_parsing, "TRANSCRIPT_PARSE_WAIT_SECONDS", 0.2)
    first = asyncio.create_task(transcript_parsing.parse(LARGE, "a.vtt", None))
    await asyncio.sleep(0.05)

    with pytest.raises(AppError) as caught:
        await transcript_parsing.parse(LARGE, "b.vtt", None)
    assert (caught.value.status_code, caught.value.code) == (503, "transcript_busy")
    assert caught.value.headers == {"Retry-After": "10"}

    # Small files do not queue behind the large one, and the event loop stays free meanwhile.
    small = asyncio.create_task(transcript_parsing.parse(SMALL, "c.vtt", None))
    await asyncio.sleep(0.05)
    held.set()
    assert (await small).ok
    assert (await first).ok
    # The slot is free again.
    assert (await transcript_parsing.parse(LARGE, "d.vtt", None)).ok


async def test_a_queued_large_parse_runs_once_the_slot_is_free(held: threading.Event) -> None:
    first = asyncio.create_task(transcript_parsing.parse(LARGE, "a.vtt", None))
    second = asyncio.create_task(transcript_parsing.parse(LARGE, "b.vtt", None))
    await asyncio.sleep(0.1)
    assert not first.done() and not second.done()
    held.set()
    results = await asyncio.gather(first, second)
    assert all(r.ok for r in results)
