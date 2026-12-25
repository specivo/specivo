"""Queue ``process_inbound_message`` for a stored message once its row has committed.

:func:`queue_after_commit` collects message ids on the session; the outermost
commit hands them to the worker (on a thread, see
:mod:`specivo.core.background_hand_off`), a rollback drops them. A hand-off
that fails (broker down) is only logged: the row stays ``received`` and the
sweeper (``sweep_inbound_messages``) queues it within a minute or two.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.background_hand_off import WAIT_SECONDS, BackgroundHandOff

logger = logging.getLogger(__name__)

_PENDING_KEY = "specivo.inbound_mail.process_after_commit"
_pool = BackgroundHandOff("inbound-mail")


def hand_off(message_ids: Sequence[int]) -> int:
    """Queue ``process_inbound_message`` for each id; returns how many were queued. Never raises."""
    from specivo.tasks.inbound_mail import process_inbound_message

    queued = 0
    for message_id in message_ids:
        try:
            process_inbound_message.apply_async(args=[message_id], retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail intake; the sweeper queues it
            logger.warning(
                "Could not queue inbound message %d (%s); the sweeper will queue it", message_id, type(exc).__name__
            )
            continue
        queued += 1
    return queued


def _hand_off_committed(message_ids: list[int]) -> None:
    _pool.submit(hand_off, sorted(set(message_ids)))


#: Messages stored by the transaction, handed to the worker once the outermost transaction commits.
_pending: AfterCommitQueue[int] = AfterCommitQueue(_PENDING_KEY, _hand_off_committed)


def queue_after_commit(session: AsyncSession | Session, message_ids: Iterable[int]) -> None:
    """Process *message_ids* once the outermost transaction of *session* commits; dropped on rollback."""
    _pending.extend(session, [int(i) for i in message_ids])


def pending(session: AsyncSession | Session) -> list[int]:
    """The ids queued on *session* and not yet handed off (tests and diagnostics)."""
    return _pending.pending(session)


def wait_for_hand_offs(timeout: float = WAIT_SECONDS) -> None:
    """Wait for the hand-offs still running on their thread."""
    _pool.wait(timeout)
