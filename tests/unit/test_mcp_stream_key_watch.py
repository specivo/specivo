"""An open MCP event stream checks its key again and closes once it is unusable (``specivo.mcp.stream_key_watch``).

A check that fails for another reason (the database unreachable) keeps the
stream open until the next check, up to ``MAX_FAILED_CHECKS`` in a row;
nothing raises out of the watch.
"""

from __future__ import annotations

import anyio
import pytest

from specivo.mcp import stream_key_watch
from specivo.mcp.stream_key_watch import close_when_key_unusable, key_usable

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream_key_watch, "RECHECK_SECONDS", 0.01)


class _Checks:
    """Answers the given outcomes in turn: an owner, None (unusable) or an exception to raise."""

    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def __call__(self) -> object | None:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def test_key_usable_is_a_fresh_check() -> None:
    assert await key_usable(_Checks((1, 2))) is True
    assert await key_usable(_Checks(None)) is False


async def test_the_stream_closes_once_the_key_is_unusable_and_not_before() -> None:
    checks, closed = _Checks((1, 2), (1, 2), None), []

    async def close() -> None:
        closed.append(True)

    with anyio.fail_after(2):
        await close_when_key_unusable(checks, close)
    assert (checks.calls, closed) == (3, [True])


async def test_a_failed_check_keeps_the_stream_and_checks_again(caplog: pytest.LogCaptureFixture) -> None:
    checks, closed = _Checks(ConnectionRefusedError("database gone"), None), []

    async def close() -> None:
        closed.append(True)

    with anyio.fail_after(2):
        await close_when_key_unusable(checks, close)
    assert (checks.calls, closed) == (2, [True])
    assert any("ConnectionRefusedError" in r.getMessage() for r in caplog.records)
    assert not any("database gone" in r.getMessage() for r in caplog.records)


async def test_too_many_failed_checks_in_a_row_close_the_stream() -> None:
    failures = [ConnectionRefusedError()] * stream_key_watch.MAX_FAILED_CHECKS
    checks, closed = _Checks(*failures), []

    async def close() -> None:
        closed.append(True)

    with anyio.fail_after(2):
        await close_when_key_unusable(checks, close)
    assert (checks.calls, closed) == (stream_key_watch.MAX_FAILED_CHECKS, [True])


async def test_a_good_check_resets_the_count_of_failed_ones() -> None:
    almost = [ConnectionRefusedError()] * (stream_key_watch.MAX_FAILED_CHECKS - 1)
    checks, closed = _Checks(*almost, (1, 2), *almost, None), []

    async def close() -> None:
        closed.append(True)

    with anyio.fail_after(2):
        await close_when_key_unusable(checks, close)
    assert (checks.calls, closed) == (2 * len(almost) + 2, [True])
