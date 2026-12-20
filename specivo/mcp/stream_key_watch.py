"""An MCP event stream lives only while its API key does.

The transport's key check (``SpvTokenVerifier``) lets a key it found usable
from an address pass again from it for ``TRANSPORT_KEY_TTL_SECONDS`` without
a DB check. That is harmless for a message POST, since every tool call checks
the key again, but an event stream (the legacy SSE GET, a Streamable HTTP
session's GET) has no tool call: it holds a connection for as long as the
client keeps it.

So a stream is opened only after a fresh check of its key (:func:`key_usable`,
no cache), and while it is open :func:`close_when_key_unusable` checks the key
again every :data:`RECHECK_SECONDS` and closes the stream once the key is
revoked, expired, deactivated or refused from the stream's address. A check
that fails for another reason (the database briefly unreachable) leaves the
stream open until the next one, since its tool calls are checked on their
own; after :data:`MAX_FAILED_CHECKS` such failures in a row the stream is
closed all the same (the client reconnects, and its key is checked then).
The first check comes at a random point of the first period, so streams
reopened together (after a restart) do not check their keys together.
A recheck does not count as use of the key (its "last used" time stays).
Each refusal is audited by the key check itself (``auth_failure``, throttled).
"""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable

import anyio

logger = logging.getLogger(__name__)

#: How often an open event stream checks its key again: a revoked key's stream closes within this time.
RECHECK_SECONDS = 60.0
#: Failed checks in a row (not refusals: the database unreachable) after which a stream is closed anyway.
MAX_FAILED_CHECKS = 5

#: Answers the owner of a usable key (anything not None), else None; ``specivo.mcp.auth.resolve_key_owner``.
KeyCheck = Callable[[], Awaitable[object | None]]


async def key_usable(check: KeyCheck) -> bool:
    """Whether the stream's key is usable now (a fresh check, never the transport's cache)."""
    return await check() is not None


async def close_when_key_unusable(check: KeyCheck, close: Callable[[], Awaitable[None]]) -> None:
    """Check the key every :data:`RECHECK_SECONDS`; once it is unusable, call *close* and return. Never raises."""
    failed = 0
    delay = random.uniform(0.5, 1.0) * RECHECK_SECONDS  # noqa: S311 - spreading load, not a secret
    while True:
        await anyio.sleep(delay)
        delay = RECHECK_SECONDS
        try:
            usable = await key_usable(check)
        except Exception as exc:  # noqa: BLE001 - a failed check keeps the stream a while; tool calls check the key
            failed += 1
            logger.warning("Could not check the API key of an open MCP stream (%s)", type(exc).__name__)
            if failed < MAX_FAILED_CHECKS:
                continue
            usable = False
        if not usable:
            logger.info("Closing an MCP event stream: its API key could not be confirmed as usable")
            await close()
            return
        failed = 0
