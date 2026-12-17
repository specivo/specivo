"""Audit batching: the audit events of a request are written after its response, in one INSERT.

A raw ASGI middleware, like those in :mod:`specivo.core.middleware`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send

from specivo.core.client_ip import client_ip_from_scope

if TYPE_CHECKING:
    from specivo.services.audit_throttle import HeldEvent

logger = logging.getLogger(__name__)

#: How long the audit rows of a cancelled request (server shutdown) may still take to be written.
FINISH_GRACE_SECONDS = 3.0

#: The tasks writing requests' audit rows right now: held here so none is dropped mid-run, and so the
#: app's shutdown can wait for them (:func:`drain`) before it closes Valkey and the database.
_finishing: set[asyncio.Task[None]] = set()


class AuditBatchMiddleware:
    """Collect audit events during a request and flush them in a single batch INSERT.

    On request start, initialises ``scope["state"]["audit_events"]`` as an empty list.
    Endpoint code (via SecurityAuditService) appends event dicts to this list instead
    of issuing individual INSERTs.

    After the response is produced, the middleware flushes all collected events in a
    single DB round-trip in a session of its own (from the ``get_db`` dependency, so a
    test's override applies).

    Throttled events (``specivo.services.audit_throttle``) are held back apart
    and decided only then, so the request asks Valkey nothing for them.

    A request cancelled (server shutdown: uvicorn cancels the requests still
    running after ``--timeout-graceful-shutdown``), before or while its
    events are written, still writes them: the writing runs in a task of its
    own, shielded, for at most :data:`FINISH_GRACE_SECONDS` once the
    cancellation came, and is cancelled past that or on a second
    cancellation, so it never holds up a shutdown. The app's lifespan waits
    for these tasks (:func:`drain`) before it closes Valkey and the database.
    A count a held event took into a claim and could not settle in that
    time is given back by the throttle's sweep; one taken without a claim
    (the claims index full) is lost with the row.

    Errors during flush are logged as warnings but never fail the response.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from specivo.services.security_audit_service import bind_audit_context, release_audit_context

        # Initialise the per-request audit event buffer. The same list is bound
        # to the context, so code without the request (record_event) fills it too.
        state = scope.setdefault("state", {})
        buffer: list[dict] = []
        state["audit_events"] = buffer
        user_agent = dict(scope.get("headers") or []).get(b"user-agent", b"").decode("latin-1") or None
        token = bind_audit_context(
            buffer,
            ip_address=client_ip_from_scope(scope),
            user_agent=user_agent,
            state=state,
            hold_throttled=True,
        )
        try:
            await self.app(scope, receive, send)
        except Exception:
            # A request that fails past the exception handlers keeps its audit trail (a refusal
            # held back before a 500 included).
            await self._finish_shielded(scope, buffer, release_audit_context(token))
            raise
        except BaseException:
            # Cancelled (server shutdown): the events still get their short grace.
            await self._finish_shielded(scope, buffer, release_audit_context(token), cancelled=True)
            raise
        await self._finish_shielded(scope, buffer, release_audit_context(token))

    async def _finish_shielded(
        self, scope: Scope, buffer: list[dict], held: list[HeldEvent], *, cancelled: bool = False
    ) -> None:
        """:meth:`_finish` in a task of its own, which a cancellation of the request does not cut short.

        Not *cancelled*, it is awaited as long as it takes. Once a
        cancellation comes (or when *cancelled*), it gets
        :data:`FINISH_GRACE_SECONDS` more, then the cancellation goes on.
        """
        if not buffer and not held:
            return
        task = asyncio.create_task(self._finish(scope, buffer, held))
        _finishing.add(task)
        task.add_done_callback(_finishing.discard)
        if not cancelled:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await _grace(task)
                raise
            return
        await _grace(task)

    async def _finish(self, scope: Scope, buffer: list[dict], held: list[HeldEvent]) -> None:
        """Decide the held throttled events (``specivo.services.audit_throttle``), then write the buffer.

        Then the throttle drops the claims of the admitted events, or gets their counts back when the write failed.
        """
        from specivo.core.statement_timeout import request_class
        from specivo.services import audit_throttle

        # Not under the request's statement timeout: a read's limit would cut off the audit write
        # it owes (and a timed-out request's events are the ones worth keeping).
        with request_class(None):
            admitted = await audit_throttle.admit_held(held) if held else []
            buffer.extend(admission.row for admission in admitted)
            stored = not buffer or await self._flush_events(buffer, scope.get("app"))
            await audit_throttle.settle(admitted, stored=stored)

    async def _flush_events(self, events: list[dict], app: object = None) -> bool:
        """Batch INSERT all collected audit events in a session of their own.

        The session comes from the ``get_db`` dependency, honouring the app's
        ``dependency_overrides`` like every endpoint does: in production a new
        session that commits on its own (so the events survive a request whose
        transaction rolled back), in tests a session on the test's rolled-back
        connection (so the rows stay inside the test). False when the write failed.
        """
        try:
            from contextlib import asynccontextmanager

            from specivo.core.database import get_db
            from specivo.services.security_audit_service import bounded_log

            overrides = getattr(app, "dependency_overrides", None) or {}
            provider = overrides.get(get_db, get_db)
            async with asynccontextmanager(provider)() as session:
                session.add_all(bounded_log(event_data) for event_data in events)
        except Exception:
            logger.warning("Batch audit flush failed", exc_info=True)
            return False
        return True


async def _grace(task: asyncio.Future[None]) -> None:
    """Wait at most :data:`FINISH_GRACE_SECONDS` for *task*, shielded from the request's cancellation; then cancel it.

    The anyio shield keeps a cancel scope above the request (Starlette's task
    groups) from cutting the wait short; a second plain cancellation of the
    request's task (the event loop shutting down) still does, and the task is
    cancelled with it.
    """
    try:
        with anyio.CancelScope(shield=True), anyio.move_on_after(FINISH_GRACE_SECONDS):
            await asyncio.shield(task)
    except Exception:
        logger.warning("Audit rows of a cancelled request could not be written", exc_info=True)
    finally:
        if not task.done():
            task.cancel()
            logger.warning("Audit rows of a cancelled request were not written within %.0f s", FINISH_GRACE_SECONDS)


async def drain(seconds: float = FINISH_GRACE_SECONDS) -> None:
    """Wait at most *seconds* for the requests' audit rows still being written (at shutdown)."""
    if _finishing:
        await asyncio.wait(set(_finishing), timeout=seconds)
