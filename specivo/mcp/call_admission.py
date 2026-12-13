"""Admission of MCP tool calls: at most so many run at once, per API key, per user and in the process.

A tool call is admitted in ``specivo.mcp.app._get_session_and_user`` before
anything else runs (the key check included), and leaves when it ends. A call
past a cap is answered at once with :data:`BUSY_MESSAGE`, the same message
whatever the cap, so a caller learns nothing about other keys.

A call counts for its key (the key's non-reversible principal) and, when the
transport's key check named the key's owner (``mcp_key_owner_var``), for that
user too: a person with many keys shares :data:`MAX_CALLS_PER_USER` over them.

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
#: Tool calls one user may have running at once over all their keys: several agents, each with a key of its own,
#: and still well under half of :data:`MAX_CALLS`, so many keys of one person cannot fill the process.
MAX_CALLS_PER_USER = 24
#: Tool calls the process runs at once. Each holds a pooled database connection (pool 10 + overflow 20):
#: about twice the pool is enough to keep it busy, and more calls would only wait for a connection.
MAX_CALLS = 64
#: What a call past either cap is told; one message for both, with nothing about other calls.
BUSY_MESSAGE = "The server is busy with too many tool calls; retry in a moment"


@dataclass(slots=True)
class _Running:
    total: int = 0
    #: Running calls by group: ``key:<principal>`` and ``user:<id>``.
    by_group: dict[str, int] = field(default_factory=dict)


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


def caller_groups() -> dict[str, int]:
    """The groups the current call counts in, with each group's cap: its key, and its key's owner when known."""
    from specivo.mcp.auth import mcp_key_owner_var

    groups = {f"key:{caller_key()}": MAX_CALLS_PER_KEY}
    owner = mcp_key_owner_var.get()
    if owner is not None:
        groups[f"user:{owner}"] = MAX_CALLS_PER_USER
    return groups


@contextmanager
def admitted() -> Iterator[None]:
    """Run the body as one admitted tool call; raise ``ToolError(BUSY_MESSAGE)`` past a cap."""
    counts = _counts()
    groups = caller_groups()
    if counts.total >= MAX_CALLS or any(counts.by_group.get(group, 0) >= cap for group, cap in groups.items()):
        raise ToolError(BUSY_MESSAGE)
    counts.total += 1
    for group in groups:
        counts.by_group[group] = counts.by_group.get(group, 0) + 1
    try:
        yield
    finally:
        counts.total -= 1
        for group in groups:
            left = counts.by_group[group] - 1
            if left:
                counts.by_group[group] = left
            else:
                del counts.by_group[group]


def running(group: str | None = None) -> int:
    """How many tool calls run now on this loop: all, or those of *group* (``key:<principal>``, ``user:<id>``)."""
    counts = _counts()
    return counts.total if group is None else counts.by_group.get(group, 0)
