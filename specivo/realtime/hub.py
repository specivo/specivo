"""The per-process hub: connections, subscriptions, grants, routing and back-pressure.

One :class:`Hub` per API process, created in the application lifespan. It
never touches Starlette: a connection is anything with the :class:`Connection`
protocol (``send_json``, ``close``), so tests drive it with fakes.

Lifecycle of a connection, as the WebSocket route uses it::

    connection_id = hub.register(ws, user_id=..., session_id=...)   # HubAtCapacity -> close 1013
    hub.send(connection_id, Envelope(MessageType.READY, {...}))
    await hub.subscribe(connection_id, "project:ACME")              # replies "subscribed" itself
    # ... or closes 1013 and raises UnknownConnection: the grant read timed out (see read_breaker)
    hub.unsubscribe(connection_id, "project:ACME")                  # replies "unsubscribed" itself
    hub.pong(connection_id)
    await hub.unregister(connection_id)                              # when the socket ends

Everything sent to a client goes through the connection's bounded queue and
its own writer task, so a slow browser never blocks the subscriber loop or
another connection, and messages to one socket are never sent concurrently.

Routing (:meth:`Hub.dispatch`, called by the broker for every channel
message):

* ``user:<id>`` topics go to that user's connections;
* ``project:<id>`` / ``issue:<id>`` topics go to subscriptions on that
  internal topic whose grant passes :func:`~specivo.realtime.topics.audience_allows`;
  the envelope carries the subscription's client topic (``project:ACME``);
* a grant older than ``grant_ttl_seconds`` (minus up to a quarter of
  jitter, so grants resolved together do not expire together) is resolved
  again in the writer before delivery, at most ``grant_refresh_concurrency``
  at a time per process, each (slot wait included) within ``grant_read_timeout_seconds``; if that
  fails, queued items for that stale grant are dropped until its retry delay
  elapses, and the next event or heartbeat tries again; a lost grant removes the subscription and the client
  gets ``unsubscribed`` with ``forbidden``;
* an event identical (type, topic, entity id) to one still waiting in the
  queue is dropped;
* a full queue closes that connection with 4408.

Control messages: ``control.session_revoked`` (``user_id``, ``session_id``)
and ``control.user_disabled`` (``user_id``) close the matching connections
with 4401; ``control.access_changed`` (``project_id`` and/or ``user_id``; with
neither, every grant) expires the matching grants and re-resolves them at
once, so a lost subscription is reported without waiting for an event. A
grant that was being read for a subscribe while any access change arrived is
read again (up to three times, then stored expired, so it is read again
before its first delivery); a refresh that moves a grant to another project
or person across an access change is read again too. A lost grant is
reported under every key the client subscribed it with. A person's
access change finds their agents' grants through an index of ``works_for_id``.

After the broker reconnects, :meth:`Hub.resync_all` marks every grant stale
(an access change published while the broker was away is lost, so each grant
is read again before its next delivery; not at once, so a reconnect does not
read every grant together) and sends ``resync`` to every connection.
Heartbeat: ``ping`` every ``heartbeat_seconds``; a connection
that missed two pongs is closed with 4408. Limits: per-user connections (the
oldest is closed with 4409), per-process connections (:class:`HubAtCapacity`),
subscriptions per connection (``limit`` refusal). Counters are logged once a
minute at INFO when non-zero.

Nothing outside ``specivo.realtime`` may import this module (import-linter
contract); producers use ``specivo.realtime.publisher``.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import random
import secrets
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from specivo.core.utils import utcnow
from specivo.realtime.envelope import (
    CLOSE_GOING_AWAY,
    CLOSE_REPLACED,
    CLOSE_SLOW_CONSUMER,
    CLOSE_TRY_AGAIN_LATER,
    CLOSE_UNAUTHENTICATED,
    CONTROL_TYPES,
    REASON_FORBIDDEN,
    REASON_LIMIT,
    REASON_NOT_FOUND,
    Envelope,
    EnvelopeError,
    MessageType,
)
from specivo.realtime.events import TOPIC_USER, LiveEvent, lacks_audience, split_topic
from specivo.realtime.hub_limits import HubLimits
from specivo.realtime.publisher import stats as publisher_stats
from specivo.realtime.read_breaker import ReadBreaker, ReadsStalled
from specivo.realtime.topics import (
    Authoriser,
    DatabaseAuthoriser,
    Grant,
    Refusal,
    TopicError,
    TopicRef,
    audience_allows,
    parse_topic,
)

logger = logging.getLogger(__name__)

#: Pings a connection may leave unanswered before it is closed.
MAX_MISSED_PONGS = 2
#: Reads of a subscribe's grant while access changes keep arriving during the read; after
#: that the last one is stored expired, so the writer reads it again before any delivery.
SUBSCRIBE_READS = 3
STATS_INTERVAL_SECONDS = 60.0


class Connection(Protocol):
    """The two calls the hub makes on a socket (Starlette's ``WebSocket`` fits)."""

    async def send_json(self, data: Any) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


class HubAtCapacity(Exception):  # noqa: N818 - reads as a condition, like StopIteration
    """The process holds ``max_connections`` already; the route closes the socket with 1013."""


class UnknownConnection(KeyError):  # noqa: N818
    """A connection id the hub does not hold (closed meanwhile)."""


@dataclass(frozen=True, slots=True)
class SubscribeResult:
    ok: bool
    topic: str
    reason: str | None = None


@dataclass(slots=True)
class _Subscription:
    client_topic: str
    grant: Grant
    ttl: float  # this grant's age limit, the setting minus up to a quarter of jitter
    # A failed refresh drops events until this deadline. A fresh grant clears it and sends resync.
    retry_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _Item:
    """A queued message. ``topic`` set: check that subscription's grant before sending."""

    envelope: Envelope
    topic: str | None = None
    event: LiveEvent | None = None
    dedup_key: tuple[Any, ...] | None = None
    refresh_only: bool = False


@dataclass(eq=False)
class _Conn:
    id: str
    user_id: int
    session_id: str | None
    socket: Connection
    queue: asyncio.Queue[_Item]
    seq: int
    opened_at: float = field(default_factory=time.monotonic)
    subs: dict[str, _Subscription] = field(default_factory=dict)  # internal topic -> subscription
    client_topics: dict[str, str] = field(default_factory=dict)  # client topic -> internal topic
    queued: set[tuple[Any, ...]] = field(default_factory=set)
    works_for_keys: set[int] = field(default_factory=set)  # the works_for_id of its grants (the hub's index)
    missed_pongs: int = 0
    writer: asyncio.Task[None] | None = None
    closed: bool = False


class Hub:
    """Routes live events to this process's connections. See the module docstring."""

    def __init__(
        self,
        *,
        authoriser: Authoriser | None = None,
        limits: HubLimits | None = None,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.authoriser: Authoriser = authoriser or DatabaseAuthoriser()
        self.limits = limits or HubLimits.from_settings()
        self._now = now
        self._conns: dict[str, _Conn] = {}
        self._by_user: dict[int, dict[str, _Conn]] = defaultdict(dict)
        self._by_topic: dict[str, set[str]] = defaultdict(set)  # internal topic -> connection ids
        # Person -> connections holding a grant that works for them, so an
        # access change of one person reaches their agents without a scan.
        self._by_works_for: dict[int, set[str]] = defaultdict(set)
        # Counts access changes; a grant read across one may predate it. Deliberately one counter
        # for every change: a subscribe crossed by an unrelated one only reads its grant once more.
        self._access_epoch = 0
        self._seq = itertools.count()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._loops: list[asyncio.Task[None]] = []
        self.counters: Counter[str] = Counter()
        # One hub per process, so this bounds the process's concurrent grant
        # re-resolutions (each takes a database connection).
        self._refresh_slots = asyncio.Semaphore(self.limits.grant_refresh_concurrency)
        # Subscribe reads: slots of their own (each holds a database connection), timeouts, the breaker.
        self._read_breaker = ReadBreaker(
            read_timeout=self.limits.grant_read_timeout_seconds, slots=self.limits.grant_refresh_concurrency
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the heartbeat and the counter log."""
        self._loops = [
            asyncio.create_task(self._every(self.limits.heartbeat_seconds, self.heartbeat), name="realtime-heartbeat"),
            asyncio.create_task(self._every(STATS_INTERVAL_SECONDS, self.log_counters), name="realtime-stats"),
        ]

    async def close(self, code: int = CLOSE_GOING_AWAY) -> None:
        """Stop the loops and close every connection (shutdown)."""
        for task in self._loops:
            task.cancel()
        for task in self._loops:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._loops = []
        for conn in list(self._conns.values()):
            self._drop(conn, code, "server shutting down")
        await self.wait_idle()

    async def wait_idle(self) -> None:
        """Wait for pending closes and refreshes (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _every(self, seconds: float, func: Callable[[], Any]) -> None:
        while True:
            await asyncio.sleep(seconds)
            try:
                func()
            except Exception:
                logger.exception("Realtime hub periodic task failed")

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------

    @property
    def connection_count(self) -> int:
        return len(self._conns)

    def subscription_count(self) -> int:
        return sum(len(c.subs) for c in self._conns.values())

    def connections_of(self, user_id: int) -> list[str]:
        """Ids of *user_id*'s connections, oldest first."""
        return [c.id for c in sorted(self._by_user.get(user_id, {}).values(), key=lambda c: c.seq)]

    def topics_of(self, connection_id: str) -> dict[str, str]:
        """Client topic -> internal topic of a connection's subscriptions."""
        return dict(self._get(connection_id).client_topics)

    def connection_sessions(self) -> list[tuple[str, int, str | None]]:
        """``(connection id, user id, session id)`` of every connection, for the session re-check."""
        return [(c.id, c.user_id, c.session_id) for c in self._conns.values()]

    def close_connection(self, connection_id: str, code: int, reason: str) -> bool:
        """Close one connection with *code* (the route's session re-check); False when it is gone."""
        conn = self._conns.get(connection_id)
        if conn is None:
            return False
        self._drop(conn, code, reason)
        return True

    def register(self, socket: Connection, *, user_id: int, session_id: str | None) -> str:
        """Add an authenticated socket; returns its connection id.

        Raises :class:`HubAtCapacity` at the per-process limit. At the
        per-user limit the user's oldest connection is closed with 4409.
        """
        if len(self._conns) >= self.limits.max_connections:
            self.counters["refused_capacity"] += 1
            raise HubAtCapacity
        mine = self._by_user.get(user_id, {})
        while len(mine) >= self.limits.max_connections_per_user:
            oldest = min(mine.values(), key=lambda c: c.seq)
            self._drop(oldest, CLOSE_REPLACED, "replaced by a newer connection")
            self.counters["replaced"] += 1
        conn = _Conn(
            id=secrets.token_urlsafe(9),
            user_id=user_id,
            session_id=session_id,
            socket=socket,
            queue=asyncio.Queue(maxsize=self.limits.send_queue_size),
            seq=next(self._seq),
        )
        self._conns[conn.id] = conn
        self._by_user[user_id][conn.id] = conn
        conn.writer = asyncio.create_task(self._writer(conn), name=f"realtime-writer-{conn.id}")
        self.counters["connected"] += 1
        logger.info("Realtime connect connection=%s user=%s", conn.id, user_id)
        return conn.id

    async def unregister(self, connection_id: str) -> None:
        """Forget a connection whose socket has ended (no close is sent)."""
        conn = self._conns.get(connection_id)
        if conn is None:
            return
        self._forget(conn, code=None)
        if conn.writer is not None and conn.writer is not asyncio.current_task():
            conn.writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await conn.writer

    def _get(self, connection_id: str) -> _Conn:
        conn = self._conns.get(connection_id)
        if conn is None:
            raise UnknownConnection(connection_id)
        return conn

    def _forget(self, conn: _Conn, code: int | None) -> None:
        if conn.closed:
            return
        conn.closed = True
        self._conns.pop(conn.id, None)
        user_conns = self._by_user.get(conn.user_id)
        if user_conns is not None:
            user_conns.pop(conn.id, None)
            if not user_conns:
                del self._by_user[conn.user_id]
        for topic in conn.subs:
            self._unindex(topic, conn.id)
        conn.subs.clear()
        conn.client_topics.clear()
        self._index_works_for(conn)
        logger.info(
            "Realtime disconnect connection=%s user=%s code=%s lifetime=%.0fs",
            conn.id,
            conn.user_id,
            code,
            time.monotonic() - conn.opened_at,
        )

    def _drop(self, conn: _Conn, code: int, reason: str) -> None:
        """Forget *conn* and close its socket with *code*, without waiting."""
        if conn.closed:
            return
        self._forget(conn, code)
        if conn.writer is not None and conn.writer is not asyncio.current_task():
            conn.writer.cancel()
        self._spawn(self._close_socket(conn.socket, code, reason))

    async def _close_socket(self, socket: Connection, code: int, reason: str) -> None:
        try:
            await socket.close(code=code, reason=reason)
        except Exception:  # the socket may already be gone
            logger.debug("Closing a realtime socket failed", exc_info=True)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _set_grant(self, conn: _Conn, sub: _Subscription, grant: Grant) -> None:
        """Give *sub* a newly resolved *grant*, with a fresh age limit, and keep the works_for index."""
        sub.grant = grant
        sub.ttl = self._ttl()
        self._index_works_for(conn)

    def _index_works_for(self, conn: _Conn) -> None:
        """Make the works_for index hold *conn* for exactly the persons its grants work for."""
        current = {s.grant.works_for_id for s in conn.subs.values() if s.grant.works_for_id is not None}
        for person_id in conn.works_for_keys - current:
            ids = self._by_works_for.get(person_id)
            if ids is not None:
                ids.discard(conn.id)
                if not ids:
                    del self._by_works_for[person_id]
        for person_id in current - conn.works_for_keys:
            self._by_works_for[person_id].add(conn.id)
        conn.works_for_keys = current

    def _unindex(self, topic: str, connection_id: str) -> None:
        ids = self._by_topic.get(topic)
        if ids is not None:
            ids.discard(connection_id)
            if not ids:
                del self._by_topic[topic]

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    def send(self, connection_id: str, envelope: Envelope) -> bool:
        """Queue a protocol message (``ready``, ``error``, ...) for one connection."""
        return self._enqueue(self._get(connection_id), _Item(envelope))

    def _enqueue(self, conn: _Conn, item: _Item) -> bool:
        if conn.closed:
            return False
        if item.dedup_key is not None and item.dedup_key in conn.queued:
            self.counters["dropped_duplicate"] += 1
            return False
        try:
            conn.queue.put_nowait(item)
        except asyncio.QueueFull:
            self.counters["overflow"] += 1
            logger.warning(
                "Realtime send queue full connection=%s user=%s; closing with %d",
                conn.id,
                conn.user_id,
                CLOSE_SLOW_CONSUMER,
            )
            self._drop(conn, CLOSE_SLOW_CONSUMER, "send queue full")
            return False
        if item.dedup_key is not None:
            conn.queued.add(item.dedup_key)
        return True

    async def _writer(self, conn: _Conn) -> None:
        while True:
            item = await conn.queue.get()
            if item.dedup_key is not None:
                conn.queued.discard(item.dedup_key)
            try:
                if item.topic is not None and not await self._still_allowed(conn, item):
                    continue
                await conn.socket.send_json(item.envelope.to_dict())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a dead socket: stop writing, let the route end it
                logger.info("Realtime send failed connection=%s (%s)", conn.id, type(exc).__name__)
                self._drop(conn, CLOSE_GOING_AWAY, "send failed")
                return
            if item.event is not None:
                self.counters["delivered"] += 1

    async def _still_allowed(self, conn: _Conn, item: _Item) -> bool:
        """Refresh a stale grant, then check the audience; False drops the item."""
        assert item.topic is not None  # noqa: S101 - guarded by the caller
        sub = conn.subs.get(item.topic)
        if sub is None:
            return False
        while self._is_stale(sub):
            if sub.retry_at is not None and self._now() < sub.retry_at:
                return False
            if not await self._refresh_grant(conn, item.topic, sub):
                return False
        if sub.retry_at is not None:
            sub.retry_at = None
            self._enqueue(conn, _Item(Envelope(MessageType.RESYNC), dedup_key=("resync",)))
        if item.refresh_only:
            return False
        if item.event is not None and not audience_allows(sub.grant, conn.user_id, item.event.audience):
            self.counters["dropped_audience"] += 1
            return False
        return True

    async def _refresh_grant(self, conn: _Conn, topic: str, sub: _Subscription) -> bool:
        """Apply the refresh if its grant is current. False stops delivery."""
        grant = sub.grant
        epoch = self._access_epoch
        try:
            async with asyncio.timeout(self.limits.grant_read_timeout_seconds), self._refresh_slots:
                result = await self.authoriser.reauthorise(conn.user_id, grant)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - fails closed: no delivery on a grant that cannot be refreshed
            # Keep the connection open and the grant stale. Drop queued items
            # for this subscription until it is time to try again.
            self.counters["grant_refresh_failed"] += 1
            logger.warning(
                "Realtime grant refresh failed connection=%s topic=%s (%s); event not delivered",
                conn.id,
                sub.client_topic,
                type(exc).__name__,
            )
            sub.retry_at = self._now() + timedelta(seconds=self.limits.grant_read_timeout_seconds)
            return False
        if conn.closed or conn.subs.get(topic) is not sub:
            return False
        if sub.grant is not grant:
            # An access change or a new subscription superseded this read.
            return True
        if isinstance(result, Refusal):
            await self._lose_subscription(conn, topic, sub)
            return False
        if self._access_epoch != epoch and (result.project_id, result.works_for_id) != (
            grant.project_id,
            grant.works_for_id,
        ):
            # The grant now rests on another project or person, and an access change for it may
            # have arrived during the read without finding this subscription: read it again.
            result = result.expired()
        self._set_grant(conn, sub, result)
        return True

    async def _lose_subscription(self, conn: _Conn, topic: str, sub: _Subscription) -> None:
        """Remove a subscription whose grant is lost and tell the client, under every key it used."""
        names = [n for n, t in conn.client_topics.items() if t == topic] or [sub.client_topic]
        self._remove_subscription(conn, topic)
        self.counters["grants_lost"] += 1
        logger.info("Realtime grant lost connection=%s user=%s topic=%s", conn.id, conn.user_id, sub.client_topic)
        for name in names:
            await conn.socket.send_json(
                Envelope(MessageType.UNSUBSCRIBED, {"topic": name, "reason": REASON_FORBIDDEN}).to_dict()
            )

    # ------------------------------------------------------------------
    # Subscriptions
    # ------------------------------------------------------------------

    async def subscribe(self, connection_id: str, client_topic: Any) -> SubscribeResult:
        """Resolve a grant for *client_topic* and subscribe; the reply is queued to the client."""
        conn = self._get(connection_id)
        topic_name = client_topic if isinstance(client_topic, str) else ""
        try:
            result, refresh_topic = await self._subscribe(conn, client_topic, topic_name)
        except TimeoutError as exc:
            # Fails closed: no grant, no subscription; the client reconnects with backoff.
            if isinstance(exc, ReadsStalled):
                self.counters["subscribe_stalled"] += 1
                logger.debug("Realtime subscribe closed connection=%s: reads are stalled", conn.id)
            else:
                self.counters["subscribe_timed_out"] += 1
                logger.warning("Realtime subscribe closed connection=%s: grant read timed out", conn.id)
            self._drop(conn, CLOSE_TRY_AGAIN_LATER, "try again later")
            raise UnknownConnection(connection_id) from None
        payload: dict[str, Any] = {"topic": result.topic}
        if not result.ok:
            payload["reason"] = result.reason
            self.counters["subscribe_refused"] += 1
            logger.info(
                "Realtime subscribe refused connection=%s user=%s topic=%r reason=%s",
                conn.id,
                conn.user_id,
                result.topic,
                result.reason,
            )
        self._enqueue(conn, _Item(Envelope(MessageType.SUBSCRIBED, payload)))
        if refresh_topic is not None:
            # After the reply, so a grant lost meanwhile reads as subscribed, then unsubscribed.
            self._enqueue_refresh(conn, refresh_topic)
        return result

    async def _subscribe(self, conn: _Conn, client_topic: Any, topic_name: str) -> tuple[SubscribeResult, str | None]:
        """Subscribe; the second value is the internal topic whose grant must be read again at once, if any."""
        try:
            ref = parse_topic(client_topic)
        except TopicError:
            return SubscribeResult(False, topic_name, REASON_NOT_FOUND), None
        if ref.name in conn.client_topics:
            return SubscribeResult(True, topic_name), None
        if len(conn.client_topics) >= self.limits.max_subscriptions:
            return SubscribeResult(False, topic_name, REASON_LIMIT), None
        resolved, superseded = await self._read_grant(conn, ref)
        if conn.closed:
            return SubscribeResult(False, topic_name, REASON_NOT_FOUND), None
        if isinstance(resolved, Refusal):
            return SubscribeResult(False, topic_name, resolved.reason), None
        # Nothing below awaits, so an access change after this point finds the subscription.
        if superseded:
            # Access kept changing while the grant was read, so it may predate a change:
            # the writer reads it again before anything is delivered on it.
            resolved = resolved.expired()
        sub = conn.subs.get(resolved.topic)
        if sub is None:
            sub = _Subscription(client_topic=topic_name, grant=resolved, ttl=self._ttl())
            conn.subs[resolved.topic] = sub
            self._by_topic[resolved.topic].add(conn.id)
        # else another key for the same target (a retired key): keep one subscription.
        conn.client_topics[ref.name] = resolved.topic
        self._set_grant(conn, sub, resolved)
        return SubscribeResult(True, topic_name), resolved.topic if superseded else None

    async def _read_grant(self, conn: _Conn, ref: TopicRef) -> tuple[Grant | Refusal, bool]:
        """Read the grant for *ref* again while access changes arrive during the read.

        A grant read across an access change may predate it, and the change
        found no subscription to expire. Read up to :data:`SUBSCRIBE_READS`
        times; the second value is True when every read was crossed by one.
        A refusal is final: refusing fails closed. Reads go through the
        :class:`~specivo.realtime.read_breaker.ReadBreaker` (slots, timeouts);
        a read that timed out, or one it refused, raises ``TimeoutError``,
        which closes the connection.
        """
        for attempt in range(SUBSCRIBE_READS):
            epoch = self._access_epoch
            resolved = await self._read_breaker.read(
                conn.user_id, lambda: self.authoriser.authorise(conn.user_id, ref), first=attempt == 0
            )
            if conn.closed or isinstance(resolved, Refusal) or self._access_epoch == epoch:
                return resolved, False
        return resolved, True

    def unsubscribe(self, connection_id: str, client_topic: Any) -> bool:
        """Drop a subscription; ``unsubscribed`` is queued either way. Returns whether one existed."""
        conn = self._get(connection_id)
        topic_name = client_topic if isinstance(client_topic, str) else ""
        existed = False
        try:
            ref = parse_topic(client_topic)
        except TopicError:
            ref = None
        if ref is not None:
            internal = conn.client_topics.get(ref.name)
            if internal is not None:
                existed = True
                self._remove_subscription(conn, internal)
        self._enqueue(conn, _Item(Envelope(MessageType.UNSUBSCRIBED, {"topic": topic_name})))
        return existed

    def _remove_subscription(self, conn: _Conn, internal_topic: str) -> None:
        conn.subs.pop(internal_topic, None)
        for name in [n for n, t in conn.client_topics.items() if t == internal_topic]:
            del conn.client_topics[name]
        self._unindex(internal_topic, conn.id)
        self._index_works_for(conn)

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def dispatch(self, message: Mapping[str, Any]) -> None:
        """Route one channel message (the broker's callback). Never raises, never blocks."""
        try:
            event = LiveEvent.from_channel_message(message)
        except EnvelopeError as exc:
            self.counters["malformed"] += 1
            logger.warning("Realtime: ignoring a malformed channel message (%s)", exc)
            return
        self.counters["received"] += 1
        if event.type in CONTROL_TYPES:
            self._control(event)
            return
        if lacks_audience(event):
            # publish() refuses these; one from an older or foreign publisher must not reach everyone.
            self.counters["dropped_no_audience"] += 1
            logger.error("Realtime: dropping %s on %s without an audience", event.type, ", ".join(event.topics))
            return
        for topic in event.topics:
            parsed = split_topic(topic)
            if parsed is None:
                continue
            kind, target_id = parsed
            if kind == TOPIC_USER:
                for conn in list(self._by_user.get(target_id, {}).values()):
                    self._enqueue(conn, self._event_item(event, None, None))
                continue
            for connection_id in list(self._by_topic.get(topic, ())):
                subscriber = self._conns.get(connection_id)
                sub = subscriber.subs.get(topic) if subscriber is not None else None
                if subscriber is None or sub is None:
                    continue
                conn = subscriber
                if not self._is_stale(sub) and not audience_allows(sub.grant, conn.user_id, event.audience):
                    self.counters["dropped_audience"] += 1
                    continue
                self._enqueue(conn, self._event_item(event, topic, sub.client_topic))

    @staticmethod
    def _event_item(event: LiveEvent, topic: str | None, client_topic: str | None) -> _Item:
        envelope = Envelope(type=event.type, payload=event.payload, topic=client_topic, id=event.id, ts=event.ts)
        return _Item(
            envelope=envelope,
            topic=topic,
            event=event,
            dedup_key=("event", event.type, topic, event.entity_id()),
        )

    def _control(self, event: LiveEvent) -> None:
        payload = event.payload
        user_id = _int_or_none(payload.get("user_id"))
        if event.type == MessageType.CONTROL_SESSION_REVOKED:
            session_id = payload.get("session_id")
            if session_id is None:
                return
            for conn in list(self._conns.values()):
                if conn.session_id == str(session_id) and (user_id is None or conn.user_id == user_id):
                    self._drop(conn, CLOSE_UNAUTHENTICATED, "session ended")
        elif event.type == MessageType.CONTROL_USER_DISABLED:
            if user_id is None:
                return
            for conn in list(self._by_user.get(user_id, {}).values()):
                self._drop(conn, CLOSE_UNAUTHENTICATED, "user disabled")
            self.expire_grants(user_id=user_id)
        elif event.type == MessageType.CONTROL_ACCESS_CHANGED:
            self.expire_grants(project_id=_int_or_none(payload.get("project_id")), user_id=user_id)

    def expire_grants(self, *, project_id: int | None = None, user_id: int | None = None, read_now: bool = True) -> int:
        """Mark grants stale for the matching project, subscriber or person.

        With *read_now* each one is read again at once, so a lost one is
        reported without waiting for an event; otherwise before its next delivery.
        """
        # Also for a grant being read right now (see _subscribe), which no loop below can reach.
        self._access_epoch += 1
        count = 0
        for conn in self._conns_concerning(user_id):
            for topic, sub in list(conn.subs.items()):
                if project_id is not None and sub.grant.project_id != project_id:
                    continue
                # Even administrator grants depend on works_for_id, though they have no person_visibility.
                if user_id is not None and user_id not in (conn.user_id, sub.grant.works_for_id):
                    continue
                sub.grant = sub.grant.expired()
                count += 1
                if read_now:
                    self._enqueue_refresh(conn, topic)
        return count

    def _conns_concerning(self, user_id: int | None) -> list[_Conn]:
        """Every connection, or those of *user_id* and those holding a grant that works for them."""
        if user_id is None:
            return list(self._conns.values())
        ids = set(self._by_user.get(user_id, {})) | self._by_works_for.get(user_id, set())
        return [self._conns[i] for i in ids if i in self._conns]

    def _enqueue_refresh(self, conn: _Conn, topic: str) -> None:
        """Have the writer read *topic*'s grant again now, so a lost one is reported without waiting for an event."""
        self._enqueue(
            conn,
            _Item(
                Envelope(MessageType.RESYNC),  # never sent: refresh_only
                topic=topic,
                dedup_key=("refresh", topic),
                refresh_only=True,
            ),
        )

    def resync_all(self) -> None:
        """Mark every grant stale and tell every connection to refetch everything (the broker reconnected).

        Control messages published while the broker was away are lost, so no
        grant is trusted until it is read again, before its next delivery.
        Reading them all at once would queue a read per subscription right when
        the database may be slow too, ahead of the heartbeat pings.
        """
        self.expire_grants(read_now=False)
        for conn in list(self._conns.values()):
            self._enqueue(conn, _Item(Envelope(MessageType.RESYNC), dedup_key=("resync",)))
        logger.info("Realtime resync sent to %d connection(s)", len(self._conns))

    # ------------------------------------------------------------------
    # Heartbeat and counters
    # ------------------------------------------------------------------

    def pong(self, connection_id: str) -> None:
        conn = self._conns.get(connection_id)
        if conn is not None:
            conn.missed_pongs = 0

    def heartbeat(self) -> None:
        """One heartbeat tick: close connections that missed two pongs, ping the rest.

        It also reads again the grants whose retry delay is over, so a client that missed events
        gets its resync even when no further event arrives on the topic.
        """
        for conn in list(self._conns.values()):
            if conn.missed_pongs >= MAX_MISSED_PONGS:
                self.counters["heartbeat_timeout"] += 1
                self._drop(conn, CLOSE_SLOW_CONSUMER, "no pong")
                continue
            conn.missed_pongs += 1
            self._enqueue(conn, _Item(Envelope(MessageType.PING), dedup_key=("ping",)))
            for topic, sub in list(conn.subs.items()):
                if sub.retry_at is not None and self._now() >= sub.retry_at:
                    self._enqueue_refresh(conn, topic)

    def _ttl(self) -> float:
        """A grant age limit with jitter, so grants resolved together do not all expire together."""
        return self.limits.grant_ttl_seconds * random.uniform(0.75, 1.0)  # noqa: S311 - jitter, not security

    def _is_stale(self, sub: _Subscription) -> bool:
        return sub.grant.is_stale(self._now(), sub.ttl)

    def log_counters(self) -> None:
        """Log and reset the event counters and the publisher's failure count (once a minute)."""
        failed = publisher_stats.pop("publish_failed", 0)
        if failed:
            self.counters["publish_failed"] += failed
        if any(self.counters.values()):
            logger.info(
                "Realtime hub: connections=%d subscriptions=%d %s",
                self.connection_count,
                self.subscription_count(),
                " ".join(f"{k}={v}" for k, v in sorted(self.counters.items()) if v),
            )
        self.counters.clear()


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except TypeError, ValueError:
        return None
