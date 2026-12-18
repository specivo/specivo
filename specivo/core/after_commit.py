"""Hand work to a callback after the outermost transaction commits; drop it on rollback.

Services that must act on committed data only (queue a Celery task, publish a
live event, delete a file) collect the items in an :class:`AfterCommitQueue`
while the transaction runs. The queue lives in ``session.info`` and follows
the transaction:

* the outermost commit hands the items to ``dispatch`` and empties the queue;
* releasing a savepoint (``begin_nested()`` ending without an error) keeps the
  items for the outermost commit. SQLAlchemy fires ``after_commit`` for a
  released savepoint too, but nothing is committed yet then;
* rolling back a savepoint drops the items queued inside it and keeps the
  earlier ones;
* rolling back the outermost transaction drops everything.

``dispatch`` runs inside SQLAlchemy's ``after_commit`` event: it must not
block, must not touch the session, and should not raise. An exception is
logged and swallowed, since the commit has already happened.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

logger = logging.getLogger(__name__)

#: ``session.info`` keys of every queue made in this process.
_queue_keys: list[str] = []
#: ``session.info`` key: the current outermost transaction has flushed writes.
_FLUSHED_KEY = "specivo.after_commit.flushed_writes"


def has_uncommitted_work(session: AsyncSession | Session) -> bool:
    """Whether the current transaction of *session* flushed writes or queued after-commit work.

    A caller that commits early to give its connection back (a read waiting
    on something slow) checks this first, so it never commits a write or
    starts after-commit work before the request is done.
    """
    return bool(session.info.get(_FLUSHED_KEY)) or any(session.info.get(key) for key in _queue_keys)


@event.listens_for(Session, "after_flush")
def _note_flush(session: Session, _flush_context: Any) -> None:
    session.info[_FLUSHED_KEY] = True


@event.listens_for(Session, "after_transaction_end")
def _forget_flush(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop(_FLUSHED_KEY, None)


class AfterCommitQueue[T]:
    """Items queued on a session, handed to *dispatch* once its outermost transaction commits.

    Create one per kind of work at import time: the constructor registers the
    session listeners for every ``Session`` in the process.
    """

    def __init__(self, key: str, dispatch: Callable[[list[T]], None]) -> None:
        #: ``session.info`` key holding the queued items.
        self.key = key
        #: ``session.info`` key: savepoint -> length of the queue when it began.
        self._marks_key = f"{key}:savepoint_marks"
        self._dispatch = dispatch
        _queue_keys.append(key)
        event.listen(Session, "after_commit", self._after_commit)
        event.listen(Session, "after_transaction_create", self._after_transaction_create)
        event.listen(Session, "after_soft_rollback", self._after_soft_rollback)
        event.listen(Session, "after_transaction_end", self._after_transaction_end)

    def append(self, session: AsyncSession | Session, item: T) -> None:
        """Queue *item* on the current transaction of *session*."""
        session.info.setdefault(self.key, []).append(item)

    def extend(self, session: AsyncSession | Session, items: Iterable[T]) -> None:
        """Queue *items* on the current transaction of *session*."""
        session.info.setdefault(self.key, []).extend(items)

    def pending(self, session: AsyncSession | Session) -> list[T]:
        """The items queued so far (a copy), for tests and diagnostics."""
        return list(session.info.get(self.key) or ())

    # -- listeners -----------------------------------------------------------

    def _after_commit(self, session: Session) -> None:
        if session.in_nested_transaction():
            # A savepoint was released: nothing is committed yet.
            return
        items: list[T] | None = session.info.pop(self.key, None)
        if not items:
            return
        try:
            self._dispatch(items)
        except Exception:  # never fail a commit that already happened
            logger.warning("Could not dispatch %d item(s) queued under %s", len(items), self.key, exc_info=True)

    def _after_transaction_create(self, session: Session, transaction: SessionTransaction) -> None:
        if transaction.nested:
            items = session.info.get(self.key)
            session.info.setdefault(self._marks_key, {})[transaction] = len(items) if items else 0

    def _after_soft_rollback(self, session: Session, previous_transaction: SessionTransaction) -> None:
        if previous_transaction.parent is None:
            session.info.pop(self.key, None)
            session.info.pop(self._marks_key, None)
            return
        marks: dict[Any, int] | None = session.info.get(self._marks_key)
        mark = marks.pop(previous_transaction, None) if marks else None
        if mark is not None:
            items = session.info.get(self.key)
            if items is not None:
                del items[mark:]

    def _after_transaction_end(self, session: Session, transaction: SessionTransaction) -> None:
        # A savepoint's mark stays until the outermost transaction ends:
        # ``after_soft_rollback`` fires after ``after_transaction_end`` and still needs it.
        if transaction.parent is None:
            session.info.pop(self._marks_key, None)
