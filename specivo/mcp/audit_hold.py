"""Hold an MCP tool call's throttled refusal rows back until the call has answered.

A meeting write by an agent on a meeting hidden from it only by the person it
acts for answers "not found", exactly as for a meeting that does not exist,
and still writes an ``on_behalf_of_refused`` audit row
(``meeting_access.audit_hidden_write``). In an HTTP request that row is held
on the request's audit context and written after the response
(``AuditBatchMiddleware``), so the answer takes the same time whether a row
is written or not. A tool call is often answered on a stream whose request
has ended (its audit context released), and the row would then be decided
and written before the answer: a timing oracle for the hidden meeting.

:func:`held_audit` binds an audit context of the call's own around the tool
(the address and user agent of the enclosing context kept),
with throttled events held back and :func:`~specivo.services.security_audit_service.record_event`
rows buffered. When the call ends, successfully or not, a task of its own
decides the held events (``audit_throttle.admit_held``), writes them and the
buffer in one session on the process engine, and settles the claims, as the
middleware does after a response. :func:`drain` waits for those tasks (the
app's shutdown, and tests that read the rows).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from specivo.services.security_audit_service import (
    bind_audit_context,
    bounded_log,
    current_request_info,
    release_audit_context,
)

if TYPE_CHECKING:
    from specivo.services.audit_throttle import HeldEvent

logger = logging.getLogger(__name__)

#: The tasks writing the held rows of finished tool calls, kept so none is dropped mid-run.
_finishing: set[asyncio.Task[None]] = set()


@asynccontextmanager
async def held_audit() -> AsyncIterator[None]:
    """Run the body with its throttled audit events held back and written after it; see the module docstring."""
    origin = current_request_info()
    buffer: list[dict[str, Any]] = []
    token = bind_audit_context(
        buffer,
        ip_address=origin["ip_address"],
        user_agent=origin["user_agent"],
        hold_throttled=True,
    )
    try:
        yield
    finally:
        held = release_audit_context(token)
        if buffer or held:
            task = asyncio.create_task(_finish(buffer, held))
            _finishing.add(task)
            task.add_done_callback(_finishing.discard)


async def _finish(buffer: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    """Decide the held events, write them with the buffered rows, then settle their claims; never raises."""
    from specivo.services import audit_throttle

    try:
        admitted = await audit_throttle.admit_held(held) if held else []
        rows = [*buffer, *(admission.row for admission in admitted)]
        stored = not rows or await _write(rows)
        await audit_throttle.settle(admitted, stored=stored)
    except Exception:  # an audit write never breaks anything else
        logger.warning("Held audit rows of an MCP tool call could not be written", exc_info=True)


async def _write(rows: list[dict[str, Any]]) -> bool:
    from specivo.core.database import get_session_factory

    try:
        async with get_session_factory()() as session:
            session.add_all(bounded_log(row) for row in rows)
            await session.commit()
    except Exception:
        logger.warning("Held audit rows of an MCP tool call could not be written", exc_info=True)
        return False
    return True


async def drain(seconds: float = 3.0) -> None:
    """Wait at most *seconds* for the held rows of finished tool calls still being written."""
    if _finishing:
        await asyncio.wait(set(_finishing), timeout=seconds)
