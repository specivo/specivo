"""Send live events to every API process, never before the database commits.

Public surface (the only realtime entry points for code outside
``specivo.realtime``):

* :func:`publish` ``(session, event)``: queue *event* on the session. It is
  sent after the outermost transaction commits and dropped when it rolls
  back. A session with ``webhook_events.SUPPRESS_KEY`` set (the import
  pipeline) queues nothing.
* :func:`publish_now` ``(event)``: send at once, for callers without a
  transaction (control messages such as ``control.session_revoked``).
* :func:`drain`: await the sends still in flight. ``task_session`` calls it
  before a Celery task's event loop ends.

How it works: events are collected in an
:class:`~specivo.core.after_commit.AfterCommitQueue` (as webhook deliveries
and notification mail are), which hands them to the current
:class:`Publisher` after the outermost commit and drops them on rollback. A
rollback to a savepoint drops the events queued inside that savepoint and
keeps the earlier ones.

Bursts: when one transaction queues more than :data:`BURST_LIMIT` events on
the same project topic (completing a sprint, a bulk edit), that topic gets a
single ``project.changed`` (payload ``project_id``, ``count``) instead. Events
that also carry other topics (an issue topic) keep those; an event left with
no topic is dropped.

The default :class:`RedisPublisher` publishes each event as JSON on
:data:`CHANNEL` through the shared client from ``specivo.core.redis``. The
send runs as a task on the running event loop; a failure is logged at ERROR,
counted in :data:`stats` and never raised, since Redis being down costs live
updates, not writes. Clients recover lost events on ``resync``, but nothing
recovers a lost control message (the hubs would trust a grant until its TTL),
so control messages are sent again after :data:`CONTROL_RETRY_DELAYS`, in a
task, until one send succeeds or the delays run out. Sending one twice does
no harm: the hubs read the database again or close sockets again (a late
``control.user_disabled`` can close the sockets of a user enabled again
meanwhile; they reconnect). :func:`drain` waits for retries too, up to
:data:`DRAIN_TIMEOUT_SECONDS` in all, then cancels what is left, so a Celery
task's loop closes cleanly; a control message cancelled that way is counted
and logged as lost.

Tests replace the publisher (:func:`set_publisher`) with a
:class:`RecordingPublisher`; the ``realtime_recorder`` fixture does that.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections import Counter
from collections.abc import Coroutine, Iterable, Sequence
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.error_text import describe_error
from specivo.core.redis import get_redis
from specivo.realtime.envelope import CONTROL_TYPES, MessageType
from specivo.realtime.events import TOPIC_PROJECT, LiveEvent, lacks_audience, split_topic
from specivo.services.webhook_events import SUPPRESS_KEY

logger = logging.getLogger(__name__)

#: The one Redis channel for every live event and control message.
CHANNEL = "specivo:rt:v1"
#: More events than this on one project topic in one transaction become one ``project.changed``.
BURST_LIMIT = 20
#: How long :func:`drain` waits for sends in flight.
DRAIN_TIMEOUT_SECONDS = 5.0
#: Seconds before each new try of a control message whose send failed (about 40 s in all,
#: each with up to a quarter of jitter either way, so messages that failed together are not retried together).
CONTROL_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0, 8.0, 30.0)

#: ``session.info`` key: live events queued by this transaction.
_PENDING_KEY = "realtime_events_pending"

#: Process-wide counters (``publish_failed``: events lost because Redis refused
#: them). The hub logs and resets them once a minute; a worker without a hub
#: still logs every failure at ERROR.
stats: Counter[str] = Counter()


class Publisher(Protocol):
    """Where committed events go."""

    def dispatch(self, events: Sequence[LiveEvent]) -> None:
        """Send *events*, committed just now. Called from ``after_commit``; must not block or raise."""

    async def send_now(self, event: LiveEvent) -> None:
        """Send one event at once; must not raise."""

    async def drain(self) -> None:
        """Wait for sends started by :meth:`dispatch` that have not finished."""


def encode(event: LiveEvent) -> str:
    return json.dumps(event.to_channel_message(), separators=(",", ":"), ensure_ascii=False)


class RedisPublisher:
    """Publishes to :data:`CHANNEL` with the shared Redis client."""

    def __init__(self, channel: str = CHANNEL) -> None:
        self.channel = channel
        self._tasks: set[asyncio.Task[None]] = set()

    def dispatch(self, events: Sequence[LiveEvent]) -> None:
        if not events:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # A synchronous session outside any event loop (a script): nothing can await a send.
            logger.warning("Live events dropped: committed outside an event loop (%d event(s))", len(events))
            return
        self._spawn(loop, self._send(list(events)))

    def _spawn(self, loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, None]) -> None:
        # A task of a Celery loop that closed before it ran never finishes, so
        # its done callback never fires: drop such tasks here.
        self._tasks = {t for t in self._tasks if not t.done() and not t.get_loop().is_closed()}
        task = loop.create_task(coro)
        # Keep a reference until it finishes, or the loop may drop the task.
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_now(self, event: LiveEvent) -> None:
        await self._send([event])

    async def drain(self) -> None:
        # Again until nothing is left: a failed control message queues its retry as a new task.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DRAIN_TIMEOUT_SECONDS
        while pending := [t for t in self._tasks if not t.done() and t.get_loop() is loop]:
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning(
                    "Live events: %d send(s) still running after %.0f s; cancelled",
                    len(pending),
                    DRAIN_TIMEOUT_SECONDS,
                )
                for task in pending:
                    task.cancel()
                await asyncio.wait(pending)
                return
            await asyncio.wait(pending, timeout=remaining)

    async def _send(self, events: list[LiveEvent], tries: int = 0) -> None:
        try:
            redis = await get_redis()
            if len(events) == 1:
                await redis.publish(self.channel, encode(events[0]))
            else:
                async with redis.pipeline(transaction=False) as pipe:
                    for event in events:
                        pipe.publish(self.channel, encode(event))
                    await pipe.execute()
        except asyncio.CancelledError:  # drain() ran out of time
            _count_lost(events, "cancelled while sending")
            raise
        except Exception as exc:  # noqa: BLE001 - Redis down costs live updates, never the write
            controls = [e for e in events if e.type in CONTROL_TYPES]
            if controls and tries < len(CONTROL_RETRY_DELAYS):
                self._retry_later(controls, tries, exc)
                events = [e for e in events if e.type not in CONTROL_TYPES]
            if events:
                _count_lost(events, describe_error(exc))

    def _retry_later(self, controls: list[LiveEvent], tries: int, exc: Exception) -> None:
        delay = CONTROL_RETRY_DELAYS[tries] * random.uniform(0.75, 1.25)  # noqa: S311 - jitter, not security
        logger.warning(
            "Could not publish %d control message(s) (%s); trying again in %.1f s",
            len(controls),
            describe_error(exc),
            delay,
        )
        self._spawn(asyncio.get_running_loop(), self._send_later(controls, tries + 1, delay))

    async def _send_later(self, controls: list[LiveEvent], tries: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            _count_lost(controls, "cancelled before the next try")
            raise
        await self._send(controls, tries)


def _count_lost(events: list[LiveEvent], why: str) -> None:
    """Count and log events that will not be sent; who recovers depends on their kind."""
    stats["publish_failed"] += len(events)
    if events[0].type in CONTROL_TYPES:  # a retry carries control messages only
        logger.error(
            "Lost %d control message(s): could not publish (%s); hubs catch up on grant expiry and session re-check",
            len(events),
            why,
        )
    else:
        logger.error("Lost %d live event(s): could not publish (%s); clients recover on resync", len(events), why)


class RecordingPublisher:
    """Test double: records instead of sending.

    ``dispatch`` (after commit) puts events in :attr:`pending`; :meth:`flush`
    moves them to :attr:`published` and returns them, standing in for the
    send. ``send_now`` records straight into :attr:`published`.
    """

    def __init__(self) -> None:
        self.pending: list[LiveEvent] = []
        self.published: list[LiveEvent] = []

    def dispatch(self, events: Sequence[LiveEvent]) -> None:
        self.pending.extend(events)

    async def send_now(self, event: LiveEvent) -> None:
        self.published.append(event)

    async def drain(self) -> None:
        return None

    def flush(self) -> list[LiveEvent]:
        """Send what was committed so far; returns those events."""
        sent, self.pending = self.pending, []
        self.published.extend(sent)
        return sent

    def clear(self) -> None:
        self.pending.clear()
        self.published.clear()

    def types(self) -> list[str]:
        """Types of everything published, in order."""
        return [e.type for e in self.published]


_publisher: Publisher = RedisPublisher()


def get_publisher() -> Publisher:
    return _publisher


def set_publisher(publisher: Publisher) -> Publisher:
    """Install *publisher*; returns the previous one so a test can restore it."""
    global _publisher
    previous = _publisher
    _publisher = publisher
    return previous


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def publish(session: AsyncSession | Session, event: LiveEvent) -> None:
    """Queue *event*; it is sent once the outermost transaction of *session* commits.

    Raises ``ValueError`` for an event on a project or issue topic without an
    audience (other than ``project.changed``): that is a programming error
    which would deliver the event to every subscriber of the topic.
    """
    if lacks_audience(event):
        logger.error("Refusing live event %s on %s: it has no audience", event.type, ", ".join(event.topics))
        raise ValueError(f"live event {event.type!r} on a project or issue topic needs an audience")
    if session.info.get(SUPPRESS_KEY):
        return
    _pending.append(session, event)


async def publish_now(event: LiveEvent) -> None:
    """Send *event* at once, outside any transaction. Never raises.

    An event on a project or issue topic without an audience is logged at
    ERROR and dropped (see :func:`publish`).
    """
    if lacks_audience(event):
        logger.error("Dropping live event %s on %s: it has no audience", event.type, ", ".join(event.topics))
        return
    try:
        await _publisher.send_now(event)
    except Exception:  # the publisher contract says it must not raise; be sure
        logger.warning("Could not publish live event %s", event.type, exc_info=True)


async def drain() -> None:
    """Wait for sends still in flight on this event loop (Celery tasks, before the loop closes)."""
    try:
        await _publisher.drain()
    except Exception:
        logger.warning("Waiting for live event sends failed", exc_info=True)


# ---------------------------------------------------------------------------
# Burst collapse
# ---------------------------------------------------------------------------


def collapse_bursts(events: Iterable[LiveEvent], limit: int = BURST_LIMIT) -> list[LiveEvent]:
    """Replace more than *limit* events on one project topic by one ``project.changed``.

    The collapsed topic is removed from each event; an event that keeps other
    topics is still sent on those, one left without topics is dropped. The
    ``project.changed`` events come last, one per collapsed project, with
    ``count`` set to the number of events it replaces.
    """
    events = list(events)
    per_project: Counter[str] = Counter(
        t for e in events for t in e.topics if (split_topic(t) or ("", 0))[0] == TOPIC_PROJECT
    )
    burst = {topic for topic, count in per_project.items() if count > limit}
    if not burst:
        return events
    kept: list[LiveEvent] = []
    for event in events:
        if not burst.intersection(event.topics):
            kept.append(event)
            continue
        remaining = tuple(t for t in event.topics if t not in burst)
        if remaining:
            kept.append(LiveEvent(event.type, remaining, event.payload, event.audience, event.id, event.ts))
    for topic in sorted(burst):
        parsed = split_topic(topic)
        if parsed is None:  # pragma: no cover - only project topics reach here
            continue
        kept.append(
            LiveEvent(
                type=MessageType.PROJECT_CHANGED,
                topics=(topic,),
                payload={"project_id": parsed[1], "count": per_project[topic]},
            )
        )
    return kept


# ---------------------------------------------------------------------------
# After commit
# ---------------------------------------------------------------------------


def _dispatch_committed(events: list[LiveEvent]) -> None:
    try:
        _publisher.dispatch(collapse_bursts(events))
    except Exception:  # never fail a commit that already happened
        logger.warning("Could not dispatch %d live event(s)", len(events), exc_info=True)


#: Live events queued by the transaction, sent once the outermost transaction commits.
_pending: AfterCommitQueue[LiveEvent] = AfterCommitQueue(_PENDING_KEY, _dispatch_committed)
