"""The WebSocket route at ``{STEALTH_PREFIX}/ws/`` and the per-process realtime runtime.

A connection goes through these steps:

1. **Handshake.** The ``Origin`` header must be the origin of ``APP_URL`` or
   name the request's own ``Host``; otherwise the handshake is refused
   (HTTP 403) before the socket is accepted. CSRF middleware does not cover
   WebSocket handshakes, so this check is the protection against cross-site
   WebSocket hijacking; the ticket is the second layer. A client address (an
   IPv6 client by its /64, ``rate_limit_subject``) may hold at most
   ``realtime_max_unauthenticated_per_ip`` sockets that have not
   authenticated yet (per process; :mod:`specivo.core.client_ip` decides the
   address, so trusted proxies are honoured).
2. **Authentication.** The first message must be ``auth`` with a ticket
   (:mod:`specivo.realtime.tickets`) within ``auth_deadline_seconds``;
   anything else, a bad ticket, a revoked or ended session or a user who is
   not active closes the socket with 4401. The session is checked again right
   after the hub registers the socket, so a revocation in between is not
   missed. A refused ticket is recorded through the auth-failure audit path
   (first failure per address and reason in the window). The client lists the protocol versions it speaks; with none in
   common the socket gets ``error`` and 4400.
3. **Registered.** The hub takes the socket (:class:`HubAtCapacity` -> 1013)
   and the client gets ``ready``. From here on every message to the socket
   goes through ``hub.send`` and the connection's writer task; the route
   only reads. ``subscribe`` / ``unsubscribe`` / ``pong`` go to the hub, which
   answers itself.

Inbound limits on every message, before and after authentication: at most
``realtime_max_message_bytes`` (close 4400) and ``realtime_inbound_messages``
per ``realtime_inbound_window_seconds`` (close 4429). Malformed JSON or an
envelope that does not parse closes with 4400.

:class:`RealtimeRuntime` is what the application lifespan starts: the hub,
the Redis broker that feeds it, and the session re-check, which every
``session_recheck_seconds`` closes with 4401 the connections whose session
was revoked or has ended, or whose user is no longer active. It is the
backstop for the control messages (``control.session_revoked``,
``control.user_disabled``) that close such sockets at once. Those messages
are lost while the broker is away, so a broker reconnect also runs the
re-check at once, besides reading every grant again (``Hub.resync_all``).

Database access opens a short session per call (:data:`SessionOpener`); a
socket never holds one.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, fields
from typing import Any, cast
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.websockets import WebSocketState

from specivo.core.client_ip import get_client_ip, rate_limit_subject
from specivo.core.config import get_settings
from specivo.core.error_text import describe_error
from specivo.core.sql_ids import id_in
from specivo.realtime.broker import Broker
from specivo.realtime.envelope import (
    CLOSE_AT_CAPACITY,
    CLOSE_PROTOCOL_ERROR,
    CLOSE_TOO_MANY_MESSAGES,
    CLOSE_UNAUTHENTICATED,
    Envelope,
    EnvelopeError,
    MessageType,
    negotiate_version,
)
from specivo.realtime.hub import Hub, HubAtCapacity, HubLimits, UnknownConnection
from specivo.realtime.tickets import TicketOwner, redeem_ticket
from specivo.realtime.topics import DatabaseAuthoriser

logger = logging.getLogger(__name__)

router = APIRouter()

#: Returns an async context manager that yields a short database session.
SessionOpener = Callable[[], AbstractAsyncContextManager[AsyncSession]]

#: Audit reason of a refused ticket.
AUDIT_REASON_TICKET = "realtime_ticket_invalid"
#: How long the route waits for the client to finish a close it started.
_CLOSE_WAIT_SECONDS = 5.0
#: Waits before the re-check after a broker reconnect runs again while the database is down.
RECONNECT_RECHECK_RETRY_SECONDS: tuple[float, ...] = (5.0, 15.0, 45.0)
RECONNECT_RECHECK_LATER_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class RouteLimits:
    """The limits the route enforces (the hub enforces :class:`HubLimits`)."""

    auth_deadline_seconds: float = 5.0
    max_message_bytes: int = 4096
    inbound_messages: int = 20
    inbound_window_seconds: float = 10.0
    max_unauthenticated_per_ip: int = 20
    session_recheck_seconds: float = 300.0

    @classmethod
    def from_settings(cls) -> RouteLimits:
        s = get_settings()
        return cls(
            max_message_bytes=s.realtime_max_message_bytes,
            inbound_messages=s.realtime_inbound_messages,
            inbound_window_seconds=float(s.realtime_inbound_window_seconds),
            max_unauthenticated_per_ip=s.realtime_max_unauthenticated_per_ip,
        )


def _factory_session() -> AbstractAsyncContextManager[AsyncSession]:
    from specivo.core.database import get_session_factory

    return get_session_factory()()


class RealtimeRuntime:
    """The hub, the broker and the session re-check of one process."""

    def __init__(
        self,
        *,
        hub: Hub,
        broker: Broker | None,
        limits: RouteLimits,
        open_session: SessionOpener,
    ) -> None:
        self.hub = hub
        self.broker = broker
        self.limits = limits
        self.open_session = open_session
        self.unauthenticated: Counter[str] = Counter()
        self._recheck: asyncio.Task[None] | None = None
        self._reconnect_check: asyncio.Task[None] | None = None
        self._recheck_again = False
        self._wake = asyncio.Event()  # a reconnect during the retry wait of the reconnect re-check

    async def start(self) -> None:
        await self.hub.start()
        if self.broker is not None:
            await self.broker.start()
        self._recheck = asyncio.create_task(self._recheck_loop(), name="realtime-session-recheck")

    async def stop(self) -> None:
        """Stop the broker and the re-checks (periodic and after a reconnect), then close every socket with 1001."""
        if self.broker is not None:
            await self.broker.stop()
        if self._recheck is not None:
            self._recheck.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recheck
            self._recheck = None
        if self._reconnect_check is not None:
            self._reconnect_check.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_check
            self._reconnect_check = None
        await self.hub.close()

    def on_broker_reconnect(self) -> None:
        """The broker is back: anything published while it was away is lost.

        Every grant is marked stale (read again before its next delivery),
        every client is told to refetch, and the session re-check runs now
        instead of at its next tick, so a session revoked or a user disabled
        meanwhile is closed. Synchronous, as the broker's callbacks must be: the
        re-check runs as a task, one at a time; a reconnect during it has it
        run once more (a flapping broker does not stack re-checks). A re-check
        that cannot reach the database runs again after
        :data:`RECONNECT_RECHECK_RETRY_SECONDS`, then every
        :data:`RECONNECT_RECHECK_LATER_SECONDS` until one reaches it, since the
        Redis revocation markers written during the outage were lost too; a
        reconnect during that wait runs it at once.
        """
        self.hub.resync_all()
        if self._reconnect_check is not None and not self._reconnect_check.done():
            self._recheck_again = True
            self._wake.set()
            return
        self._reconnect_check = asyncio.get_running_loop().create_task(
            self._recheck_after_reconnect(), name="realtime-reconnect-recheck"
        )

    async def _recheck_after_reconnect(self) -> None:
        while True:
            self._recheck_again = False
            self._wake.clear()
            delays = itertools.chain(RECONNECT_RECHECK_RETRY_SECONDS, itertools.repeat(RECONNECT_RECHECK_LATER_SECONDS))
            # While the database is down: Redis markers written during the outage were lost with it.
            while await self._reconnect_recheck_skipped():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), next(delays))
                if self._recheck_again:
                    break
            if not self._recheck_again:
                return

    async def _reconnect_recheck_skipped(self) -> bool:
        """One re-check after a reconnect; True when it could not reach the database."""
        try:
            return (await self._check_sessions())[1]
        except Exception:
            logger.exception("Realtime session re-check after a broker reconnect failed")
            return False

    # -- unauthenticated sockets per client address ----------------------

    def claim_unauthenticated(self, ip: str) -> bool:
        if self.unauthenticated[ip] >= self.limits.max_unauthenticated_per_ip:
            return False
        self.unauthenticated[ip] += 1
        return True

    def release_unauthenticated(self, ip: str) -> None:
        self.unauthenticated[ip] -= 1
        if self.unauthenticated[ip] <= 0:
            del self.unauthenticated[ip]

    # -- session re-check -------------------------------------------------

    async def _recheck_loop(self) -> None:
        while True:
            await asyncio.sleep(self.limits.session_recheck_seconds)
            try:
                await self.recheck_sessions()
            except Exception:
                logger.exception("Realtime session re-check failed")

    async def recheck_sessions(self) -> int:
        """Close (4401) connections whose session ended or whose user is not active; returns how many."""
        return (await self._check_sessions())[0]

    async def _check_sessions(self) -> tuple[int, bool]:
        """:meth:`recheck_sessions`; the second value is True when the database could not be reached.

        The database is authoritative (a revocation deletes the session's
        refresh rows); the Redis revoked-session marker only shortens the
        window, so a Redis failure skips the marker and the database check still
        runs. A database failure closes only the sessions Redis reported
        revoked: the control messages are the primary signal, and closing every
        socket on a blip would only bring every client back at once.
        """
        snapshot = self.hub.connection_sessions()
        if not snapshot:
            return 0, False
        session_ids = sorted({sid for _cid, _uid, sid in snapshot if sid})
        revoked = await _revoked_sessions(session_ids) or set()
        try:
            active_users, live_sessions = await self.live_state(
                {uid for _cid, uid, _sid in snapshot}, [sid for sid in session_ids if sid not in revoked]
            )
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            # Fail-open on purpose for sockets already open: a database blip
            # closes nothing (see the docstring). A bug propagates to the loop.
            # Sessions Redis reported revoked are still closed: that answer needs no database.
            logger.warning("Realtime session re-check skipped: database unavailable (%s)", describe_error(exc))
            return self._close_where(snapshot, lambda _uid, sid: sid is not None and sid in revoked), True
        closed = self._close_where(
            snapshot,
            lambda uid, sid: not (uid in active_users and sid is not None and sid in live_sessions),
        )
        return closed, False

    def _close_where(
        self, snapshot: list[tuple[str, int, str | None]], ended: Callable[[int, str | None], bool]
    ) -> int:
        """Close (4401) the connections of *snapshot* whose (user, session) *ended*; returns how many."""
        closed = 0
        for connection_id, user_id, session_id in snapshot:
            if ended(user_id, session_id) and self.hub.close_connection(
                connection_id, CLOSE_UNAUTHENTICATED, "session ended"
            ):
                closed += 1
                self.hub.counters["session_recheck_closed"] += 1
        return closed

    async def live_state(self, user_ids: set[int], session_ids: list[str]) -> tuple[set[int], set[str]]:
        """Which of *user_ids* are active, and which of *session_ids* still have an unexpired refresh row."""
        from specivo.models.user import User
        from specivo.services.session_service import SessionService

        uuids = []
        for sid in session_ids:
            with contextlib.suppress(ValueError):
                uuids.append(uuid.UUID(sid))
        async with self.open_session() as session:
            active = set(
                (
                    await session.execute(select(User.id).where(id_in(User.id, user_ids), User.status == "active"))
                ).scalars()
            )
            live = {str(sid) for sid in await SessionService().live_session_ids(session, uuids)}
        return active, live


def create_runtime(
    *,
    open_session: SessionOpener | None = None,
    with_broker: bool = True,
    **overrides: Any,
) -> RealtimeRuntime:
    """Build the runtime from the settings; *overrides* replace fields of :class:`HubLimits` or :class:`RouteLimits`.

    *open_session* defaults to a session from ``get_session_factory()``.
    Tests pass one on their own connection and leave the broker out.
    """
    hub_fields = {f.name for f in fields(HubLimits)}
    route_fields = {f.name for f in fields(RouteLimits)}
    unknown = set(overrides) - hub_fields - route_fields
    if unknown:
        raise TypeError(f"unknown realtime limits: {sorted(unknown)}")
    hub_limits = HubLimits.from_settings()
    hub_limits = HubLimits(**{**_asdict(hub_limits), **{k: v for k, v in overrides.items() if k in hub_fields}})
    route_limits = RouteLimits.from_settings()
    route_limits = RouteLimits(**{**_asdict(route_limits), **{k: v for k, v in overrides.items() if k in route_fields}})
    opener = open_session or _factory_session
    hub = Hub(authoriser=DatabaseAuthoriser(opener), limits=hub_limits)
    broker = Broker(hub.dispatch) if with_broker else None
    runtime = RealtimeRuntime(hub=hub, broker=broker, limits=route_limits, open_session=opener)
    if broker is not None:
        broker.on_reconnect = runtime.on_broker_reconnect
    return runtime


def _asdict(obj: Any) -> dict[str, Any]:
    return {f.name: getattr(obj, f.name) for f in fields(obj)}


# ---------------------------------------------------------------------------
# Handshake checks
# ---------------------------------------------------------------------------

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _host_port(netloc_host: str | None, port: int | None, scheme: str) -> str | None:
    if not netloc_host:
        return None
    host = netloc_host.strip("[]").rstrip(".").lower()
    if port is None or port == _DEFAULT_PORTS.get(scheme):
        return host
    return f"{host}:{port}"


def _origin_parts(value: str) -> tuple[str, str] | None:
    """``(scheme, host[:port])`` of an origin or URL, the default port left out; None when unreadable."""
    try:
        parts = urlsplit(value.strip())
        scheme = parts.scheme.lower()
        hostport = _host_port(parts.hostname, parts.port, scheme)
    except ValueError:
        return None
    if scheme not in ("http", "https") or hostport is None:
        return None
    return scheme, hostport


def origin_allowed(origin: str | None, host: str | None, app_url: str) -> bool:
    """Whether a handshake's ``Origin`` is the origin of *app_url* or names the request's ``Host``."""
    if not origin:
        return False
    parsed = _origin_parts(origin)
    if parsed is None:
        return False
    if parsed == _origin_parts(app_url):
        return True
    if not host:
        return False
    scheme, origin_hostport = parsed
    request_host = _origin_parts(f"{scheme}://{host.strip()}")
    return request_host is not None and request_host[1] == origin_hostport


# ---------------------------------------------------------------------------
# Inbound limits
# ---------------------------------------------------------------------------


class _InboundClosed(Exception):  # noqa: N818 - control flow, not an error
    """The route has to close the socket with ``code``."""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class _Inbound:
    """Reads one client message at a time and applies the size and rate limits."""

    def __init__(self, websocket: WebSocket, limits: RouteLimits) -> None:
        self.websocket = websocket
        self.limits = limits
        self._times: deque[float] = deque()

    async def receive(self) -> Envelope:
        """The next message as an envelope; raises :class:`_InboundClosed` or ``WebSocketDisconnect``."""
        message = await self.websocket.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(code=message.get("code", 1000), reason=message.get("reason"))
        text = message.get("text")
        if text is None:
            data = message.get("bytes")
            if data is None:
                raise _InboundClosed(CLOSE_PROTOCOL_ERROR, "empty message")
            if len(data) > self.limits.max_message_bytes:
                raise _InboundClosed(CLOSE_PROTOCOL_ERROR, "message too large")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _InboundClosed(CLOSE_PROTOCOL_ERROR, "message is not UTF-8") from exc
        elif len(text) > self.limits.max_message_bytes or len(text.encode("utf-8")) > self.limits.max_message_bytes:
            raise _InboundClosed(CLOSE_PROTOCOL_ERROR, "message too large")
        self._count()
        try:
            return Envelope.from_dict(json.loads(text))
        except (ValueError, EnvelopeError) as exc:
            raise _InboundClosed(CLOSE_PROTOCOL_ERROR, "malformed message") from exc

    def _count(self) -> None:
        now = time.monotonic()
        window_start = now - self.limits.inbound_window_seconds
        while self._times and self._times[0] <= window_start:
            self._times.popleft()
        if len(self._times) >= self.limits.inbound_messages:
            raise _InboundClosed(CLOSE_TOO_MANY_MESSAGES, "too many messages")
        self._times.append(now)


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------


@router.websocket("/ws/")
async def realtime_socket(websocket: WebSocket) -> None:
    """Live updates for a signed-in browser; see the module docstring for the protocol."""
    runtime: RealtimeRuntime | None = getattr(websocket.app.state, "realtime", None)
    if runtime is None:
        # Live updates are switched off: refuse the handshake.
        await websocket.close()
        return
    origin = websocket.headers.get("origin")
    if not origin_allowed(origin, websocket.headers.get("host"), get_settings().app_url):
        runtime.hub.counters["refused_origin"] += 1
        logger.info("Realtime handshake refused: origin %r not allowed", (origin or "")[:200])
        await websocket.close()
        return
    ip = get_client_ip(websocket) or "unknown"
    # An IPv6 client usually holds a whole /64: count it as one address.
    subject = rate_limit_subject(ip)
    if not runtime.claim_unauthenticated(subject):
        runtime.hub.counters["refused_unauthenticated"] += 1
        logger.info("Realtime handshake refused: too many unauthenticated sockets from %s", subject)
        await websocket.close()
        return

    inbound = _Inbound(websocket, runtime.limits)
    try:
        await websocket.accept()
        owner = await _authenticate(websocket, runtime, inbound)
    except WebSocketDisconnect:
        owner = None
    finally:
        runtime.release_unauthenticated(subject)
    if owner is None:
        return

    hub = runtime.hub
    try:
        connection_id = hub.register(websocket, user_id=owner.user_id, session_id=owner.session_id)
    except HubAtCapacity:
        await _close(websocket, CLOSE_AT_CAPACITY, "server at capacity")
        return
    try:
        # A revocation published between the check in _authenticate and
        # register() found no socket to close; its Redis marker and deleted
        # refresh rows are already visible, so check once more now that the
        # hub would receive any later control message.
        if not await _session_usable(runtime, owner):
            hub.close_connection(connection_id, CLOSE_UNAUTHENTICATED, "session ended")
            await _wait_closed(websocket)
            return
        hub.send(
            connection_id,
            Envelope(
                MessageType.READY,
                {
                    "connection_id": connection_id,
                    "heartbeat_seconds": hub.limits.heartbeat_seconds,
                    "user_id": owner.user_id,
                },
            ),
        )
        await _serve(websocket, hub, connection_id, inbound)
    finally:
        await hub.unregister(connection_id)


async def _authenticate(websocket: WebSocket, runtime: RealtimeRuntime, inbound: _Inbound) -> TicketOwner | None:
    """Wait for ``auth``; returns the ticket's owner, or None after closing the socket."""
    try:
        envelope = await asyncio.wait_for(inbound.receive(), timeout=runtime.limits.auth_deadline_seconds)
    except TimeoutError:
        await _close(websocket, CLOSE_UNAUTHENTICATED, "authentication timeout")
        return None
    except _InboundClosed as exc:
        await _close(websocket, exc.code, exc.reason)
        return None
    if envelope.type != MessageType.AUTH:
        await _close(websocket, CLOSE_UNAUTHENTICATED, "authentication required")
        return None
    if negotiate_version(envelope.payload.get("versions")) is None:
        with contextlib.suppress(Exception):
            await websocket.send_json(
                Envelope(
                    MessageType.ERROR, {"code": "unsupported_version", "message": "No common protocol version"}
                ).to_dict()
            )
        await _close(websocket, CLOSE_PROTOCOL_ERROR, "unsupported version")
        return None
    owner = await redeem_ticket(envelope.payload.get("ticket"))
    if owner is None:
        await _audit_refused_ticket(websocket, runtime)
        await _close(websocket, CLOSE_UNAUTHENTICATED, "invalid ticket")
        return None
    if not await _session_usable(runtime, owner):
        await _close(websocket, CLOSE_UNAUTHENTICATED, "session ended")
        return None
    return owner


async def _session_usable(runtime: RealtimeRuntime, owner: TicketOwner) -> bool:
    """The ticket's session is not revoked, still live, and its user is active (fails closed)."""
    from specivo.core.security import is_access_token_revoked
    from specivo.models.user import User

    if await is_access_token_revoked(None, owner.session_id):
        return False
    try:
        async with runtime.open_session() as session:
            user = await session.get(User, owner.user_id)
            if user is None or user.status != "active" or user.is_system_principal:
                return False
        _active, live = await runtime.live_state({owner.user_id}, [owner.session_id])
        return owner.session_id in live
    except Exception as exc:  # noqa: BLE001 - fails closed: a session that cannot be checked is refused
        logger.warning("Realtime authentication refused: session check failed (%s)", describe_error(exc))
        return False


async def _audit_refused_ticket(websocket: WebSocket, runtime: RealtimeRuntime) -> None:
    """Record a refused ticket like other refused credentials: throttled per address, with a count of repeats."""
    try:
        from specivo.core.refused_credential import audit_refused_credential
        from specivo.services.security_audit_service import SecurityAuditService

        info = SecurityAuditService.request_info(cast(Request, websocket))
        # No request audit context on a socket: the row is decided at once, in a session of its own.
        async with runtime.open_session() as session:
            # A ticket names no API key.
            await audit_refused_credential(session, AUDIT_REASON_TICKET, source="realtime", api_key_id=None, **info)
    except Exception:
        logger.warning("Security audit logging failed for a refused realtime ticket", exc_info=True)


async def _serve(websocket: WebSocket, hub: Hub, connection_id: str, inbound: _Inbound) -> None:
    """Read client messages until the socket ends."""
    while True:
        try:
            envelope = await inbound.receive()
        except WebSocketDisconnect, RuntimeError:
            return
        except _InboundClosed as exc:
            logger.info("Realtime connection=%s closed: %s", connection_id, exc.reason)
            hub.close_connection(connection_id, exc.code, exc.reason)
            await _wait_closed(websocket)
            return
        try:
            await _handle(hub, connection_id, envelope)
        except UnknownConnection:
            # The hub closed this connection meanwhile (revoked, replaced, slow).
            await _wait_closed(websocket)
            return


async def _handle(hub: Hub, connection_id: str, envelope: Envelope) -> None:
    payload = envelope.payload
    if envelope.type == MessageType.SUBSCRIBE:
        await hub.subscribe(connection_id, payload.get("topic"))
    elif envelope.type == MessageType.UNSUBSCRIBE:
        hub.unsubscribe(connection_id, payload.get("topic"))
    elif envelope.type == MessageType.PONG:
        hub.pong(connection_id)
    elif envelope.type == MessageType.AUTH:
        hub.send(
            connection_id,
            Envelope(MessageType.ERROR, {"code": "already_authenticated", "message": "Already authenticated"}),
        )
    else:
        hub.send(
            connection_id,
            Envelope(MessageType.ERROR, {"code": "unknown_type", "message": "Unknown message type"}),
        )


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    """Close a socket the hub does not hold (before registration)."""
    if websocket.application_state == WebSocketState.DISCONNECTED:
        return
    with contextlib.suppress(Exception):
        await websocket.close(code=code, reason=reason)


async def _wait_closed(websocket: WebSocket) -> None:
    """Let the client finish a close the hub started, so the socket is not ended with 1000 first."""
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_CLOSE_WAIT_SECONDS):
            while websocket.client_state != WebSocketState.DISCONNECTED:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return


async def _revoked_sessions(session_ids: list[str]) -> set[str] | None:
    """Which of *session_ids* carry the revoked-session marker; None when Redis cannot be asked."""
    if not session_ids:
        return set()
    from specivo.core.redis import REDIS_ERRORS, get_redis
    from specivo.core.security import REVOKED_SESSION_PREFIX

    try:
        redis = await get_redis()
        async with redis.pipeline(transaction=False) as pipe:
            for sid in session_ids:
                pipe.exists(f"{REVOKED_SESSION_PREFIX}{sid}")
            found = await pipe.execute()
    except REDIS_ERRORS as exc:
        logger.warning("Realtime session re-check skipped: Redis unavailable (%s)", describe_error(exc))
        return None
    return {sid for sid, hit in zip(session_ids, found, strict=True) if hit}
