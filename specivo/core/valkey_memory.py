"""How much memory Valkey uses, against a warning threshold.

Valkey (``REDIS_URL``) is the Celery broker, the rate-limit store, the audit
throttle's state and a cache at once, so the bundled server runs without
``maxmemory`` and without an eviction policy: evicting keys would drop
rate-limit counters, throttle counts and queued tasks. Memory is watched
instead. The threshold is ``VALKEY_MEMORY_WARN_MB``; when the server has a
``maxmemory`` of its own, :data:`MAXMEMORY_WARN_SHARE` of it, whichever is
lower. The health endpoint reports it as ``redis_memory``
(:func:`recent_valkey_memory`, read at most every :data:`HEALTH_CACHE_SECONDS`,
so a flood of health requests does not tie up Valkey connections), and the
``check-valkey-memory`` beat task logs a warning while the threshold is passed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

#: With a ``maxmemory`` set on the server, warn once this share of it is used.
MAXMEMORY_WARN_SHARE = 0.8
#: How long a reading waits for Valkey.
READ_TIMEOUT_SECONDS = 1.0
#: How long the health endpoint reuses a reading.
HEALTH_CACHE_SECONDS = 10.0
_MIB = 1024 * 1024

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ValkeyMemory:
    """One reading of ``INFO memory``, in bytes."""

    used: int
    #: The server's own limit (0: none).
    maxmemory: int
    #: The warning threshold (0: no warning).
    warn_at: int

    @property
    def high(self) -> bool:
        return 0 < self.warn_at <= self.used

    @property
    def status(self) -> str:
        """``high`` past the threshold, else ``ok``."""
        return "high" if self.high else "ok"


def warn_threshold(warn_mb: int, maxmemory: int) -> int:
    """The threshold in bytes: *warn_mb* MiB (0: none), lowered to a share of *maxmemory* when that is set."""
    limits = [warn_mb * _MIB] if warn_mb > 0 else []
    if maxmemory > 0:
        limits.append(int(maxmemory * MAXMEMORY_WARN_SHARE))
    return min(limits, default=0)


async def read_valkey_memory(redis: Any, warn_mb: int) -> ValkeyMemory:
    """Read Valkey's memory use within :data:`READ_TIMEOUT_SECONDS`; raises when Valkey cannot be asked."""
    info = await asyncio.wait_for(redis.info("memory"), READ_TIMEOUT_SECONDS)
    used = int(info.get("used_memory", 0))
    maxmemory = int(info.get("maxmemory", 0))
    return ValkeyMemory(used=used, maxmemory=maxmemory, warn_at=warn_threshold(warn_mb, maxmemory))


_last: tuple[float, ValkeyMemory] | None = None
#: The clock of that reuse (a test can patch it here without touching the event loop's).
_clock = time.monotonic


async def recent_valkey_memory(redis: Any, warn_mb: int) -> ValkeyMemory:
    """:func:`read_valkey_memory`, reusing a reading younger than :data:`HEALTH_CACHE_SECONDS` (per process)."""
    global _last
    now = _clock()
    if _last is None or now - _last[0] >= HEALTH_CACHE_SECONDS:
        _last = (now, await read_valkey_memory(redis, warn_mb))
    return _last[1]


async def check_valkey_memory(warn_mb: int) -> ValkeyMemory | None:
    """Read Valkey's memory and log a warning past the threshold; None (logged) when Valkey cannot be asked."""
    from specivo.core.redis import get_redis

    try:
        memory = await read_valkey_memory(await get_redis(), warn_mb)
    except Exception:
        logger.warning("Valkey memory check: Valkey unavailable", exc_info=True)
        return None
    if memory.high:
        logger.warning(
            "Valkey uses %d MiB of memory, past the warning threshold of %d MiB (maxmemory: %s). "
            "Valkey is also the task broker and the rate-limit store: find what grows "
            "(valkey-cli --bigkeys, INFO keyspace) before it runs out.",
            memory.used // _MIB,
            memory.warn_at // _MIB,
            f"{memory.maxmemory // _MIB} MiB" if memory.maxmemory else "none",
        )
    return memory
