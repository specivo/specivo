"""Test helpers for notification e-mail.

In tests nothing reaches Celery: the hand-off after commit
(``deliver_notification_emails.delay``) is patched away by the autouse
``_no_notification_mail_queue`` fixture, and the rows written in the test's
transaction are invisible to any other connection anyway. These helpers run
the delivery on the test's own session instead, so a test patches
``send_notification_email.delay`` and reads the mails it captured. The
hand-off runs on a thread: call ``wait_for_hand_offs()`` before asserting on
the ``deliver_notification_emails.delay`` mock.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from unittest.mock import MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.services.notification_email import BATCH_SIZE, deliver_due, wait_for_hand_offs


async def sweep_mail(session: AsyncSession, *, at: datetime | None = None, later: timedelta | None = None) -> int:
    """Run the sweeper on *session* as if it were *at* (default now, plus *later*); returns the mails queued.

    ``later=timedelta(hours=1)`` sends the delayed mail too (the delay is 60 minutes at most).
    """
    now = (at or utcnow()) + (later or timedelta(0))
    sent = 0
    while True:
        result = await deliver_due(session, now=now)
        sent += result.sent
        if result.stopped or result.selected < BATCH_SIZE:
            return sent


async def deliver_handed_over(session: AsyncSession, handoff: MagicMock) -> int:
    """Run ``deliver_notification_emails`` on *session* for each call recorded by *handoff* (its ``delay`` mock).

    Waits first for the hand-offs still running on their threads.
    """
    wait_for_hand_offs()
    sent = 0
    for call in handoff.call_args_list:
        ids: Iterable[int] = call.args[0]
        result = await deliver_due(session, ids=ids)
        sent += result.sent
    handoff.reset_mock()
    return sent


__all__ = ["deliver_handed_over", "sweep_mail", "wait_for_hand_offs"]
