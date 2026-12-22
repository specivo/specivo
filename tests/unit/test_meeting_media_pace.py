"""Meeting media pace: the minimum rate over a sliding window for uploads and sends, the deadline, the stale-part age.

The body is a fake iterator and the clock a patched one: each chunk says at
which second it arrives, so nothing here sleeps.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from specivo.core.config import Settings
from specivo.core.constants import (
    MEETING_MEDIA_DEADLINE_BYTES_PER_SECOND,
    MEETING_MEDIA_DEADLINE_MIN_SECONDS,
    MEETING_MEDIA_MAX_SIZE_MB_CEILING,
    MEETING_MEDIA_MIN_BYTES_PER_SECOND,
    MEETING_MEDIA_SEND_MAX_SECONDS,
    MEETING_MEDIA_STREAM_IDLE_SECONDS,
    MEETING_MEDIA_STREAM_MAX_BLOCKED_SECONDS,
    MEETING_MEDIA_STREAM_MIN_BYTES_PER_SECOND,
)
from specivo.core.exceptions import AppError
from specivo.services import meeting_media_pace, meeting_media_upload
from specivo.services.meeting_media_pace import (
    RateWindow,
    SendPace,
    StreamPace,
    UploadPace,
    deadline_seconds,
    longest_deadline_seconds,
    stale_part_age,
)

pytestmark = pytest.mark.unit

KIB = 1024
MIB = 1024 * KIB
RATE = MEETING_MEDIA_MIN_BYTES_PER_SECOND


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(meeting_media_upload, "_clock", fake)
    return fake


def _body(clock: FakeClock, plan: list[tuple[float, int]]) -> AsyncIterator[bytes]:
    """Chunks of *size* bytes arriving at *second* after the start, in order."""
    start = clock.now

    async def gen() -> AsyncIterator[bytes]:
        for second, size in plan:
            clock.now = start + second
            yield b"x" * size

    return gen()


async def _drain(clock: FakeClock, plan: list[tuple[float, int]], deadline: float = 3600.0) -> int:
    received = 0
    async for chunk in meeting_media_upload._chunks(_body(clock, plan), 10**12, deadline):
        received += len(chunk)
    return received


def _refused(exc: pytest.ExceptionInfo[AppError]) -> None:
    assert exc.value.status_code == 408 and exc.value.code == "request_timeout"


async def test_fast_then_trickle_is_refused_though_its_average_is_above_the_minimum(clock: FakeClock) -> None:
    """10 MiB in the first second, then 1 KiB every 10 s: the average stays far above 8 KiB/s for minutes."""
    plan = [(1.0, 10 * MIB)] + [(1.0 + 10 * i, KIB) for i in range(1, 30)]
    with pytest.raises(AppError) as exc:
        await _drain(clock, plan)
    _refused(exc)
    # Refused within the first trickling window, while the average over the whole upload was still high.
    refused_at = clock.now - 1000.0
    assert refused_at <= 75
    assert (10 * MIB) / refused_at > RATE


async def test_a_steady_slow_but_valid_upload_passes(clock: FakeClock) -> None:
    """Just above 8 KiB/s for 20 minutes, one chunk every 2 s."""
    chunk = 2 * RATE + 64
    plan = [(2.0 * i, chunk) for i in range(1, 600)]
    assert await _drain(clock, plan) == chunk * 599


async def test_bursts_within_the_idle_timeout_pass_when_every_window_has_enough(clock: FakeClock) -> None:
    """A full minute's worth every 50 s: every 60 s window holds at least one burst."""
    burst = 60 * RATE
    plan = [(50.0 * i, burst) for i in range(1, 20)]
    assert await _drain(clock, plan) == burst * 19


async def test_the_first_window_is_not_judged(clock: FakeClock) -> None:
    """A slow start is allowed while the first 60 s have not passed."""
    plan = [(float(i), 10) for i in range(1, 59)] + [(59.0, 60 * RATE)]
    assert await _drain(clock, plan) == 58 * 10 + 60 * RATE


async def test_a_slow_start_is_refused_once_the_first_window_has_passed(clock: FakeClock) -> None:
    plan = [(float(i), 10) for i in range(1, 62)]
    with pytest.raises(AppError) as exc:
        await _drain(clock, plan)
    _refused(exc)
    assert clock.now - 1000.0 == 60.0


async def test_a_slow_window_after_a_good_start_is_refused(clock: FakeClock) -> None:
    plan = [(float(i), 2 * RATE) for i in range(1, 120)] + [(120.0 + 2 * i, RATE) for i in range(1, 60)]
    with pytest.raises(AppError) as exc:
        await _drain(clock, plan)
    _refused(exc)


async def test_the_deadline_refuses_an_upload_that_keeps_the_rate(clock: FakeClock) -> None:
    """Fast enough for every window, but still sending when the deadline passes."""
    plan = [(float(i), 16 * KIB) for i in range(1, 2000)]
    with pytest.raises(AppError) as exc:
        await _drain(clock, plan, deadline=600.0)
    _refused(exc)
    assert clock.now - 1000.0 == pytest.approx(600.0, abs=1.0)


async def test_the_deadline_is_checked_before_waiting_for_the_next_chunk(clock: FakeClock) -> None:
    pace = UploadPace(clock(), 600.0)
    clock.now += 600.0
    with pytest.raises(AppError) as exc:
        pace.remaining(clock())
    _refused(exc)


async def test_a_pause_past_the_deadline_is_refused_as_late(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait for the next chunk is cut at the deadline, not at the idle timeout."""
    import asyncio

    monkeypatch.setattr(meeting_media_upload, "MEETING_MEDIA_BODY_IDLE_SECONDS", 30.0)

    async def stalled() -> AsyncIterator[bytes]:
        yield b"x"
        await asyncio.sleep(10)
        yield b"y"

    with pytest.raises(AppError) as exc:
        async for _chunk in meeting_media_upload._chunks(stalled(), 100, 0.05):
            pass
    _refused(exc)
    assert exc.value.message == UploadPace(0.0, 1.0).late().message


def test_the_ring_stays_short_for_a_body_of_tiny_chunks() -> None:
    pace = UploadPace(0.0, 10_000.0)
    for i in range(1, 200_000):
        pace.arrived(i / 1000, RATE)  # a chunk every millisecond, plenty fast
    assert len(pace._window._samples) <= 2 * 61 + 2


# ---------------------------------------------------------------------------
# The deadline and the stale-part age
# ---------------------------------------------------------------------------


def test_the_deadline_at_the_default_limit_is_about_33_minutes() -> None:
    assert deadline_seconds(500 * MIB) == pytest.approx(500 * MIB / (256 * KIB))
    assert 33 * 60 <= deadline_seconds(500 * MIB) < 34 * 60


def test_the_deadline_is_never_under_ten_minutes() -> None:
    assert deadline_seconds(1 * MIB) == MEETING_MEDIA_DEADLINE_MIN_SECONDS == 600
    assert deadline_seconds(500 * MIB, declared=2 * MIB) == 600


def test_a_smaller_declared_size_sets_the_deadline() -> None:
    assert deadline_seconds(500 * MIB, declared=300 * MIB) == pytest.approx(300 * MIB / (256 * KIB))
    # A declared size over the limit does not lengthen it.
    assert deadline_seconds(500 * MIB, declared=900 * MIB) == deadline_seconds(500 * MIB)


def test_the_ceiling_is_the_settings_bound() -> None:
    field = Settings.model_fields["meeting_media_max_size_mb"]
    assert any(getattr(m, "le", None) == MEETING_MEDIA_MAX_SIZE_MB_CEILING for m in field.metadata)


def test_stale_parts_outlive_the_longest_upload() -> None:
    longest = longest_deadline_seconds()
    assert longest >= MEETING_MEDIA_MAX_SIZE_MB_CEILING * MIB / MEETING_MEDIA_DEADLINE_BYTES_PER_SECOND
    assert stale_part_age().total_seconds() > longest
    assert stale_part_age().total_seconds() - longest == meeting_media_pace.MEETING_MEDIA_STALE_PART_MARGIN_SECONDS
    # Hours, not a day: about 2 h 45 min at the 2000 MB ceiling.
    assert 2 * 3600 < stale_part_age().total_seconds() < 3 * 3600


def test_the_longest_deadline_covers_every_allowed_limit() -> None:
    for mb in (1, 500, MEETING_MEDIA_MAX_SIZE_MB_CEILING):
        assert deadline_seconds(mb * MIB + 64 * KIB) <= longest_deadline_seconds()


# ---------------------------------------------------------------------------
# The send pace of a recording response
# ---------------------------------------------------------------------------


def test_a_send_is_never_judged_in_its_first_window() -> None:
    clock = FakeClock()
    pace = SendPace(clock)
    clock.now += 59.0
    assert pace.ended() is None


def test_a_stalled_send_is_too_slow_without_a_new_byte() -> None:
    clock = FakeClock()
    pace = SendPace(clock)
    pace.sent(RATE * 120)  # two windows' worth at the start, then nothing
    clock.now += 59.0
    assert pace.ended() is None
    clock.now += 2.0
    assert pace.ended() == "too_slow"  # the burst is older than the window: only the stall counts


def test_a_steady_send_keeps_going() -> None:
    clock = FakeClock()
    pace = SendPace(clock)
    for _ in range(600):
        clock.now += 1.0
        pace.sent(RATE)
        assert pace.ended() is None
    assert pace.sent_bytes == 600 * RATE


def test_the_window_rule_is_the_uploads_one() -> None:
    """Sends and uploads share one rule: the same minimum over the same window."""
    window = RateWindow(0.0)
    assert window.min_rate == MEETING_MEDIA_MIN_BYTES_PER_SECOND
    assert window.window == meeting_media_pace.MEETING_MEDIA_RATE_WINDOW_SECONDS


# ---------------------------------------------------------------------------
# The pace of a stream (playback): only the time sends wait for the reader counts
# ---------------------------------------------------------------------------

STREAM_RATE = MEETING_MEDIA_STREAM_MIN_BYTES_PER_SECOND


def _send(pace: StreamPace, clock: FakeClock, size: int, waited: float) -> None:
    """One chunk handed over: its send waits *waited* seconds for the reader, then completes."""
    pace.sending()
    clock.now += waited
    pace.sent(size)


def test_a_paused_player_is_cut_only_after_one_send_waited_two_minutes() -> None:
    assert MEETING_MEDIA_STREAM_MAX_BLOCKED_SECONDS == 120.0
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(20):  # the read-ahead fills at once
        _send(pace, clock, 64 * KIB, 0.01)
    pace.sending()  # then the player pauses: this send waits
    clock.now += 119.0
    assert pace.ended() is None  # a download would have been cut after one window
    clock.now += 1.0
    assert pace.ended() == "stalled"


def test_a_paused_player_that_resumes_within_two_minutes_goes_on() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(20):  # the read-ahead: more than a window's worth at the floor
        _send(pace, clock, 64 * KIB, 0.01)
    _send(pace, clock, 64 * KIB, 110.0)  # paused, then resumed: the waiting send completes
    for _ in range(100):
        _send(pace, clock, 64 * KIB, 0.05)
    assert pace.ended() is None


def test_a_pause_restarts_the_window_and_a_trickle_after_it_is_still_cut() -> None:
    assert MEETING_MEDIA_STREAM_IDLE_SECONDS < MEETING_MEDIA_STREAM_MAX_BLOCKED_SECONDS
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(20):
        _send(pace, clock, 64 * KIB, 0.01)
    _send(pace, clock, 64 * KIB, 90.0)  # a pause of the player: alone it would fail any window
    assert pace.ended() is None
    step = 64 * KIB / (STREAM_RATE / 2)
    assert step < MEETING_MEDIA_STREAM_IDLE_SECONDS
    ended = None
    for _ in range(100):
        _send(pace, clock, 64 * KIB, step)
        ended = pace.ended()
        if ended is not None:
            break
    assert ended == "too_slow"


def test_a_pause_at_exactly_idle_restarts_the_window() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(20):
        _send(pace, clock, 64 * KIB, 0.01)
    before = pace.blocked
    _send(pace, clock, 64 * KIB, MEETING_MEDIA_STREAM_IDLE_SECONDS)
    assert pace.blocked == before  # forgiven: not on the window's clock


def test_waiting_just_past_idle_before_every_chunk_is_still_cut() -> None:
    """Pauses are forgiven only after a window's worth at the floor, so they cannot be used to trickle."""
    clock = FakeClock()
    pace = StreamPace(clock)
    ended = None
    for _ in range(50):
        _send(pace, clock, 64 * KIB, MEETING_MEDIA_STREAM_IDLE_SECONDS + 1.0)
        ended = pace.ended()
        if ended is not None:
            break
    assert ended == "too_slow"
    assert pace.blocked <= 3 * (MEETING_MEDIA_STREAM_IDLE_SECONDS + 1.0)


def test_waiting_just_under_the_stall_limit_before_every_chunk_is_still_cut() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(3):
        _send(pace, clock, 64 * KIB, MEETING_MEDIA_STREAM_MAX_BLOCKED_SECONDS - 1.0)
        if pace.ended() is not None:
            break
    assert pace.ended() == "too_slow"


def test_time_between_sends_does_not_count() -> None:
    """The app being slow to hand over the next chunk is not the reader being slow."""
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(10):
        _send(pace, clock, 64 * KIB, 0.01)
        clock.now += 600.0  # nothing is being sent
        assert pace.ended() is None


def test_a_trickling_reader_is_still_cut() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    ended = None
    sends = 0
    step = 64 * KIB / (STREAM_RATE / 2)  # half the floor, every second of it waiting for the reader
    while ended is None and sends < 100:
        _send(pace, clock, 64 * KIB, step)
        sends += 1
        ended = pace.ended()
    assert ended == "too_slow"
    # Judged once a window of waiting had passed, not hours later.
    assert pace.blocked <= meeting_media_pace.MEETING_MEDIA_RATE_WINDOW_SECONDS + 2 * step


def test_a_reader_just_above_the_floor_goes_on() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    step = 64 * KIB / (STREAM_RATE * 1.1)  # each chunk waits a little less than the floor allows
    for _ in range(500):
        _send(pace, clock, 64 * KIB, step)
        assert pace.ended() is None


def test_a_fast_reader_is_never_cut() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    for _ in range(10_000):
        _send(pace, clock, 64 * KIB, 0.002)
        assert pace.ended() is None
    assert pace.sent_bytes == 10_000 * 64 * KIB


def test_a_stream_ends_at_the_same_lifetime_as_a_download() -> None:
    clock = FakeClock()
    pace = StreamPace(clock)
    assert pace.max_seconds == MEETING_MEDIA_SEND_MAX_SECONDS
    clock.now += MEETING_MEDIA_SEND_MAX_SECONDS - 1
    assert pace.ended() is None
    clock.now += 1.0
    assert pace.ended() == "too_long"


def test_the_download_pace_still_counts_wall_time() -> None:
    """The download keeps the wall-clock rule: a reader that stops for a window is cut, waiting or not."""
    clock = FakeClock()
    pace = SendPace(clock)
    pace.sending()
    pace.sent(64 * KIB)
    pace.sending()
    clock.now += 61.0
    assert pace.ended() == "too_slow"
