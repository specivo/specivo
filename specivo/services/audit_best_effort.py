"""Audit writes that must never break the action they record.

An endpoint that has already decided (a sign-in refused or granted, a user
locked, a key revoked) records the decision in the security audit log. A
failure of that write must not change the decision: a refusal stays a
refusal, and an action that went through is not turned into an error. So the
write is wrapped in :func:`best_effort_audit`, which logs the failure and
carries on.

The log line names the action, the ids given as context and the error's class
(see :func:`specivo.core.error_text.describe_error`), never the error's text:
a database error quotes its statement's parameters, which can hold what a
person typed into a login form.
"""

from __future__ import annotations

import logging
import traceback
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from specivo.core.error_text import describe_error

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@asynccontextmanager
async def best_effort_audit(session: AsyncSession, action: str, **context: int | str | None) -> AsyncIterator[None]:
    """Run the audit write in the block, in a savepoint; on failure log one WARNING and go on.

    The request's own pending writes (a refresh row, a counter reset, a hash
    upgrade) are flushed first, outside the handler: their failure is the
    request's, not the audit's, and propagates. The block then runs in a
    savepoint, so a failed audit insert is rolled back alone and leaves the
    request's transaction usable. Keep any ``commit`` out of the block.

    *context* holds ids and fixed names that help find the failure (``user_id``,
    ``provider``). Never pass a password, token, key, session id or typed text.
    """
    await session.flush()
    try:
        async with session.begin_nested():
            yield
    except Exception as exc:  # noqa: BLE001 - an audit write never breaks the action it records; logged below
        details = " ".join(f"{key}={value}" for key, value in context.items())
        logger.warning("security_audit.write_failed action=%s %s error=%s", action, details, describe_error(exc))
        # Where it failed, for debugging: the frames only, never the message (it can quote typed text).
        frames = "".join(traceback.format_tb(exc.__traceback__))
        logger.debug("security_audit.write_failed action=%s %s at:\n%s", action, type(exc).__name__, frames)
