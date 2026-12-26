"""The subscribe read breaker: per-user stalls, opening for everyone, the half-open probe."""

from __future__ import annotations

import asyncio

import pytest

from specivo.realtime import read_breaker
from specivo.realtime.read_breaker import PER_USER_READS, STALL_SECONDS, ReadBreaker, ReadsStalled

pytestmark = pytest.mark.unit

ALICE, BOB, CAROL = 1, 2, 3


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(read_breaker.time, "monotonic", c)
    return c


def test_a_users_timeout_stalls_only_that_user(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    assert breaker.admit(ALICE) is False
    assert breaker.admit(BOB) is True
    assert not breaker.is_open
    clock.now += STALL_SECONDS + 0.1
    assert breaker.admit(ALICE) is True


def test_timeouts_of_two_users_open_it_for_everyone(clock, caplog):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    clock.now += 1
    breaker.timed_out(BOB, probe=False)
    assert breaker.is_open
    assert breaker.admit(CAROL) is False
    assert "failing subscribes fast" in caplog.text


def test_timeouts_further_apart_than_the_window_do_not_open_it(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    clock.now += STALL_SECONDS + 0.1
    breaker.timed_out(BOB, probe=False)
    assert not breaker.is_open


def test_one_probe_when_the_window_ends(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    breaker.timed_out(BOB, probe=False)
    clock.now += STALL_SECONDS + 0.1
    assert breaker.admit(CAROL) is None  # the probe
    assert breaker.admit(3 + 1) is False  # only one at a time
    breaker.timed_out(CAROL, probe=True)  # a new window
    assert breaker.admit(5) is False
    clock.now += STALL_SECONDS + 0.1
    assert breaker.admit(5) is None
    breaker.succeeded(5, probe=True)
    assert not breaker.is_open
    assert breaker.admit(6) is True


def test_a_probe_that_ends_otherwise_lets_another_through(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    breaker.timed_out(BOB, probe=False)
    clock.now += STALL_SECONDS + 0.1
    assert breaker.admit(CAROL) is None
    breaker.released(probe=True)
    assert breaker.admit(4) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_concurrent_reads_after_the_window_make_one_probe(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    breaker.timed_out(BOB, probe=False)
    clock.now += STALL_SECONDS + 0.1
    release = asyncio.Event()
    reads = 0

    async def read() -> str:
        nonlocal reads
        reads += 1
        await release.wait()
        return "grant"

    tasks = [asyncio.create_task(breaker.read(10 + i, read)) for i in range(5)]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert reads == 1
    assert results.count("grant") == 1
    assert sum(isinstance(r, ReadsStalled) for r in results) == 4
    assert not breaker.is_open  # the probe answered


@pytest.mark.asyncio(loop_scope="function")
async def test_a_read_that_times_out_is_recorded(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)

    async def read() -> None:
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await breaker.read(ALICE, read)
    assert breaker.admit(ALICE) is False


def test_a_slow_probe_does_not_reopen_a_breaker_closed_meanwhile(clock):
    breaker = ReadBreaker(read_timeout=0.05, slots=2)
    breaker.timed_out(ALICE, probe=False)
    breaker.timed_out(BOB, probe=False)
    clock.now += STALL_SECONDS + 0.1
    assert breaker.admit(CAROL) is None  # the probe starts
    breaker.succeeded(4, probe=False)  # a read admitted earlier answers
    breaker.timed_out(CAROL, probe=True)  # then the probe times out
    assert not breaker.is_open


@pytest.mark.asyncio(loop_scope="function")
async def test_waiting_for_a_slot_is_not_a_stalled_read():
    """A queue (a restart burst) is contention: the breaker stays closed."""
    breaker = ReadBreaker(read_timeout=0.05, slots=1)
    reads = 0

    async def read() -> None:
        nonlocal reads
        reads += 1

    async with breaker._slots:  # the only slot is busy throughout
        results = await asyncio.gather(
            *(breaker.read(uid, read) for uid in (ALICE, BOB, CAROL)), return_exceptions=True
        )
    assert all(isinstance(r, ReadsStalled) for r in results)
    assert reads == 0
    assert not breaker.is_open
    assert all(breaker.admit(uid) is True for uid in (ALICE, BOB, CAROL))


@pytest.mark.asyncio(loop_scope="function")
async def test_one_user_holds_at_most_a_few_reads():
    breaker = ReadBreaker(read_timeout=5.0, slots=20)
    release = asyncio.Event()

    async def read() -> str:
        await release.wait()
        return "grant"

    tasks = [asyncio.create_task(breaker.read(ALICE, read)) for _ in range(PER_USER_READS + 2)]
    await asyncio.sleep(0)
    other = asyncio.create_task(breaker.read(BOB, read))
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert results.count("grant") == PER_USER_READS
    assert sum(isinstance(r, ReadsStalled) for r in results) == 2
    assert await other == "grant"
    assert breaker.admit(ALICE) is True  # refusals over the cap are not stalls


@pytest.mark.asyncio(loop_scope="function")
async def test_the_slot_wait_is_bounded_below_the_read_timeout(monkeypatch):
    monkeypatch.setattr(read_breaker, "SLOT_WAIT_SECONDS", 0.05)
    breaker = ReadBreaker(read_timeout=60.0, slots=1)
    loop = asyncio.get_running_loop()

    async def read() -> None:
        return None

    async with breaker._slots:
        started = loop.time()
        with pytest.raises(ReadsStalled):
            await breaker.read(ALICE, read)
    assert loop.time() - started < 1.0  # the slot wait, not the 60 s read timeout
