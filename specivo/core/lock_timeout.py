"""A ``lock_timeout`` for one block of work in a transaction that may go on after it.

``SET LOCAL`` (or ``set_config(..., true)``) lasts until the *transaction*
ends. Releasing a savepoint does not undo it, and neither does the end of a
block of code: a short limit meant for one statement then applies to
everything else the transaction does. That bites a request session that keeps
working after the block (the admin dashboard reads several sections in one
transaction), and every test, whose requests share one connection in which a
commit only releases a savepoint.

:func:`local_lock_timeout` sets the limit for the block and puts the
caller's value back when it ends. When a statement of the block fails
(``DBAPIError``), the transaction, or the savepoint the caller opened around
the block, is aborted: the caller must roll it back, which undoes the setting.
For any other error the value is put back if the transaction can still run a
statement.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

_CURRENT = text("SELECT current_setting('lock_timeout')")
_SET = text("SELECT set_config('lock_timeout', :value, true)")


@asynccontextmanager
async def local_lock_timeout(session: AsyncSession, value: str) -> AsyncIterator[None]:
    """Run the block with ``lock_timeout`` *value* (``'200ms'``, ``'10s'``); the previous value comes back after it."""
    previous = await session.scalar(_CURRENT)
    await session.execute(_SET, {"value": value})
    try:
        yield
    except DBAPIError:
        # The statement failed, so the transaction (or the savepoint around this block) is
        # aborted: the caller's rollback restores the value.
        raise
    except Exception:
        # The transaction may still run a statement; if it cannot, its rollback restores the
        # value. (A cancelled task is left alone: its session is closed, which rolls back too.)
        with suppress(SQLAlchemyError):
            await session.execute(_SET, {"value": previous})
        raise
    await session.execute(_SET, {"value": previous})
