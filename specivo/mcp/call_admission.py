"""Admission of MCP tool calls: at most so many run at once, per API key and in the process.

A tool call is admitted in ``specivo.mcp.app._get_session_and_user`` before
anything else runs (the key check included), and leaves when it ends. A call
past a cap is answered at once with :data:`BUSY_MESSAGE`, the same message
whatever the cap, so a caller learns nothing about other keys.

The counts are of tool calls running, never of audit rows: whether a call
wrote rows (``specivo.mcp.audit_hold``) does not change how long it stays
admitted, because its rows are queued without an await when it ends. So the
answer "busy" cannot depend on whether earlier calls were refused.

The check never waits: a counter per event loop (a semaphore that is only
ever tried, never waited on), taken and given back synchronously.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from mcp.server.mcpserver.exceptions import ToolError

#: Tool calls one API key may have running at once. An agent with a few parallel subagents runs a handful;
#: 16 leaves room for that and keeps one key to a quarter of :data:`MAX_CALLS`.
MAX_CALLS_PER_KEY = 16
#: Tool calls the process runs at once. Each holds a pooled database connection (pool 10 + overflow 20):
#: about twice the pool is enough to keep it busy, and more calls would only wait for a connection.
MAX_CALLS = 64
#: What a call past either cap is told; one message for both, with nothing about other calls.
BUSY_MESSAGE = "The server is busy with too many tool calls; retry in a moment"


@dataclass(slots=True)
class _Running:
    total: int = 0
    by_key: dict[str, int] = field(default_factory=dict)


#: One count per event loop, like every other per-loop state of the MCP server.
_running: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Running] = weakref.WeakKeyDictionary()


def _counts() -> _Running:
    loop = asyncio.get_running_loop()
    counts = _running.get(loop)
    if counts is None:
        counts = _running[loop] = _Running()
    return counts


def caller_key() -> str:
    """The calling API key's non-reversible principal; "" without a key."""
    from specivo.mcp.auth import key_principal, mcp_raw_key_var

    raw_key = mcp_raw_key_var.get()
    return key_principal(raw_key) if raw_key else ""


@contextmanager
def admitted() -> Iterator[None]:
    """Run the body as one admitted tool call; raise ``ToolError(BUSY_MESSAGE)`` past a cap."""
    counts = _counts()
    key = caller_key()
    own = counts.by_key.get(key, 0)
    if own >= MAX_CALLS_PER_KEY or counts.total >= MAX_CALLS:
        raise ToolError(BUSY_MESSAGE)
    counts.total += 1
    counts.by_key[key] = own + 1
    try:
        yield
    finally:
        counts.total -= 1
        left = counts.by_key[key] - 1
        if left:
            counts.by_key[key] = left
        else:
            del counts.by_key[key]


def running(key: str | None = None) -> int:
    """How many tool calls run now on this loop: all of them, or those of *key* (a principal)."""
    counts = _counts()
    return counts.total if key is None else counts.by_key.get(key, 0)
