"""The 409 answers of recurring pattern writes that lost an optimistic lock.

``lock_version`` is a ``version_id_col``: a write checks the version it was
sent, and SQLAlchemy raises ``StaleDataError`` when the row's version moved
between that check and the flush. These helpers turn either into a
``ConflictError`` (409) instead of a 500.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Awaitable, Callable, Iterator

from sqlalchemy.orm.exc import StaleDataError

from specivo.core.exceptions import ConflictError
from specivo.core.i18n import gettext as _


def stale(current_lock_version: int | None = None) -> ConflictError:
    """The 409 of a save made with a ``lock_version`` that is no longer the pattern's."""
    details = None if current_lock_version is None else {"current_lock_version": current_lock_version}
    return ConflictError(message=_("This pattern was changed by someone else. Reload and try again."), details=details)


def stale_issue() -> ConflictError:
    """The 409 of an occurrence whose generated issue changed while an override was applied to it."""
    return ConflictError(message=_("The issue of this occurrence was changed by someone else. Reload and try again."))


def conflict_on_stale[**P, R](
    conflict: Callable[[], ConflictError],
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """A decorator answering a write that lost an optimistic lock between its check and its flush with *conflict*.

    ``lock_version`` is a ``version_id_col``: SQLAlchemy raises
    ``StaleDataError`` when the row's version moved after it was read; the
    decorated write answers 409, not 500.
    """

    def decorate(method: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(method)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return await method(*args, **kwargs)
            except StaleDataError as exc:
                raise conflict() from exc

        return wrapper

    return decorate


#: For the writes whose only versioned row is the pattern.
stale_as_conflict = conflict_on_stale(stale)


@contextlib.contextmanager
def pattern_write() -> Iterator[None]:
    """A block writing the pattern alone: its lost lock answers :func:`stale` whatever decorates the method."""
    try:
        yield
    except StaleDataError as exc:
        raise stale() from exc
