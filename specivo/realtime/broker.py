"""The Redis pub/sub subscriber of one process.

One :class:`Broker` per API process subscribes to the channel
``specivo:rt:v1`` (:data:`specivo.realtime.publisher.CHANNEL`) on a Redis
connection of its own, not the shared pool of ``specivo.core.redis``: a
subscribed connection cannot run other commands, and it lives as long as the
process.

Every message is decoded from JSON and passed to ``on_message`` (the hub's
``dispatch``). When the connection drops, the broker reconnects with
exponential backoff and full jitter (``0.5 s`` doubling up to ``30 s``);
after every successful reconnect, not the first connect, it calls
``on_reconnect`` (the hub's ``resync_all``), since anything published
meanwhile is lost: Redis pub/sub delivers at most once.

Callbacks must be quick and synchronous; exceptions they raise are logged and
the loop continues.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from collections.abc import Callable
from typing import Any

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from specivo.realtime.publisher import CHANNEL

logger = logging.getLogger(__name__)

BACKOFF_INITIAL_SECONDS = 0.5
BACKOFF_MAX_SECONDS = 30.0
#: How long one read waits for a message before it checks for a stop.
_READ_TIMEOUT_SECONDS = 1.0
#: The subscriber pings Redis this often, so a connection that died silently is noticed.
_HEALTH_CHECK_SECONDS = 30


class Broker:
    """Subscribes to the realtime channel and feeds a callback. See the module docstring."""

    def __init__(
        self,
        on_message: Callable[[dict[str, Any]], None],
        on_reconnect: Callable[[], None] | None = None,
        *,
        redis_url: str | None = None,
        channel: str = CHANNEL,
        backoff_initial: float = BACKOFF_INITIAL_SECONDS,
        backoff_max: float = BACKOFF_MAX_SECONDS,
    ) -> None:
        if redis_url is None:
            from specivo.core.config import get_settings

            redis_url = get_settings().redis_url
        self.redis_url = redis_url
        self.channel = channel
        self.on_message = on_message
        self.on_reconnect = on_reconnect
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.connected = asyncio.Event()
        self.reconnects = 0
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    async def start(self) -> None:
        """Start the subscriber task (returns at once; :attr:`connected` is set once subscribed)."""
        if self._task is None:
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="realtime-broker")

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.connected.clear()

    async def _run(self) -> None:
        delay = self.backoff_initial
        ever_connected = False
        while not self._stopping:
            # No retries inside redis-py: it would reconnect and resubscribe
            # silently, and the hub would never know to send ``resync``.
            client = aioredis.from_url(
                self.redis_url,
                decode_responses=True,
                retry=Retry(NoBackoff(), 0),
                health_check_interval=_HEALTH_CHECK_SECONDS,
            )
            pubsub = client.pubsub()
            try:
                await pubsub.subscribe(self.channel)
                self.connected.set()
                delay = self.backoff_initial
                if ever_connected:
                    self.reconnects += 1
                    logger.info("Realtime broker reconnected to Redis")
                    self._call(self.on_reconnect)
                ever_connected = True
                await self._read(pubsub)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Redis gone: back off and reconnect  # noqa: BLE001
                self.connected.clear()
                wait = random.uniform(0, delay)  # noqa: S311 - jitter, not security
                logger.warning("Realtime broker lost Redis (%s: %s); retrying in %.1f s", type(exc).__name__, exc, wait)
                await asyncio.sleep(wait)
                delay = min(delay * 2, self.backoff_max)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()
                with contextlib.suppress(Exception):
                    await client.aclose()

    async def _read(self, pubsub: Any) -> None:
        while not self._stopping:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=_READ_TIMEOUT_SECONDS)
            if message is None or message.get("type") != "message":
                continue
            try:
                data = json.loads(message["data"])
            except (TypeError, ValueError):
                logger.warning("Realtime broker: ignoring a message that is not JSON")
                continue
            if isinstance(data, dict):
                self._call(self.on_message, data)

    @staticmethod
    def _call(func: Callable[..., None] | None, *args: Any) -> None:
        if func is None:
            return
        try:
            func(*args)
        except Exception:
            logger.exception("Realtime broker callback failed")
