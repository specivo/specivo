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

How it works, following ``specivo.services.webhook_events``: events are
collected in ``session.info``; an ``after_commit`` listener hands them to the
current :class:`Publisher`; ``after_soft_rollback`` of the outermost
transaction clears them. A rollback to a savepoint drops the events queued
inside that savepoint and keeps the earlier ones. This differs from the
webhook outbox on purpose: its rows roll back with the savepoint by
themselves, while this queue lives outside the database.

Bursts: when one transaction queues more than :data:`BURST_LIMIT` events on
the same project topic (completing a sprint, a bulk edit), that topic gets a
single ``project.changed`` (payload ``project_id``, ``count``) instead. Events
that also carry other topics (an issue topic) keep those; an event left with
no topic is dropped.

The default :class:`RedisPublisher` publishes each event as JSON on
:data:`CHANNEL` through the shared client from ``specivo.core.redis``. The
send runs as a task on the running event loop; a failure is logged at ERROR,
counted in :data:`stats` and never raised, since Redis being down costs live
updates, not writes.

Tests replace the publisher (:func:`set_publisher`) with a
:class:`RecordingPublisher`; the ``realtime_recorder`` fixture does that.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.redis import get_redis
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import TOPIC_PROJECT, LiveEvent, lacks_audience, split_topic
from specivo.services.webhook_events import SUPPRESS_KEY

logger = logging.getLogger(__name__)

#: The one Redis channel for every live event and control message.
CHANNEL = "specivo:rt:v1"
#: More events than this on one project topic in one transaction become one ``project.changed``.
BURST_LIMIT = 20
#: How long :func:`drain` waits for sends in flight.
DRAIN_TIMEOUT_SECONDS = 5.0

#: ``session.info`` key: live events queued by this transaction.
_PENDING_KEY = "realtime_events_pending"
#: ``session.info`` key: savepoint -> length of the queue when it began.
_MARKS_KEY = "realtime_events_savepoint_marks"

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
        # A task of a Celery loop that closed before it ran never finishes, so
        # its done callback never fires: drop such tasks here.
        self._tasks = {t for t in self._tasks if not t.done() and not t.get_loop().is_closed()}
        task = loop.create_task(self._send(list(events)))
        # Keep a reference until it finishes, or the loop may drop the task.
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_now(self, event: LiveEvent) -> None:
        await self._send([event])

    async def drain(self) -> None:
        loop = asyncio.get_running_loop()
        pending = [t for t in self._tasks if not t.done() and t.get_loop() is loop]
        if not pending:
            return
        _done, still = await asyncio.wait(pending, timeout=DRAIN_TIMEOUT_SECONDS)
        if still:
            logger.warning("Live events: %d send(s) still running after %.0f s", len(still), DRAIN_TIMEOUT_SECONDS)

    async def _send(self, events: list[LiveEvent]) -> None:
        try:
            redis = await get_redis()
            if len(events) == 1:
                await redis.publish(self.channel, encode(events[0]))
            else:
                async with redis.pipeline(transaction=False) as pipe:
                    for event in events:
                        pipe.publish(self.channel, encode(event))
                    await pipe.execute()
        except Exception as exc:  # Redis down costs live updates, never the write  # noqa: BLE001
            stats["publish_failed"] += len(events)
            logger.error(
                "Lost %d live event(s): could not publish (%s: %s); clients recover on resync",
                len(events),
                type(exc).__name__,
                exc,
            )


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
    session.info.setdefault(_PENDING_KEY, []).append(event)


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
# Session listeners
# ---------------------------------------------------------------------------


@sa_event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        # SQLAlchemy also fires after_commit when a savepoint is released;
        # nothing is committed yet, so the queue waits for the outermost commit.
        return
    pending: list[LiveEvent] | None = session.info.pop(_PENDING_KEY, None)
    if not pending:
        return
    try:
        _publisher.dispatch(collapse_bursts(pending))
    except Exception:  # never fail a commit that already happened
        logger.warning("Could not dispatch %d live event(s)", len(pending), exc_info=True)


@sa_event.listens_for(Session, "after_transaction_create")
def _after_transaction_create(session: Session, transaction: Any) -> None:
    if transaction.nested:
        pending = session.info.get(_PENDING_KEY)
        session.info.setdefault(_MARKS_KEY, {})[transaction] = len(pending) if pending else 0


@sa_event.listens_for(Session, "after_soft_rollback")
def _after_soft_rollback(session: Session, previous_transaction: Any) -> None:
    if previous_transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)
        session.info.pop(_MARKS_KEY, None)
        return
    marks: dict[Any, int] | None = session.info.get(_MARKS_KEY)
    mark = marks.pop(previous_transaction, None) if marks else None
    if mark is not None:
        # Events queued inside the rolled-back savepoint describe writes that are gone.
        pending = session.info.get(_PENDING_KEY)
        if pending is not None:
            del pending[mark:]


@sa_event.listens_for(Session, "after_transaction_end")
def _after_transaction_end(session: Session, transaction: Any) -> None:
    if transaction.parent is None:
        session.info.pop(_MARKS_KEY, None)
