"""Celery tasks for notification e-mail.

- ``send_notification_email``: send one mail over SMTP.
- ``deliver_notification_emails``: mail notification rows that were due when
  their transaction committed (mentions, assignments, replies), handed over by
  ``specivo.services.notification_email`` after commit.
- ``sweep_notification_emails``: every minute (beat), mail every row whose
  ``email_due_at`` has passed: the delayed kinds, and rows whose hand-off was
  lost. Runs under a ``beat_lock``; the row locks keep a concurrent
  ``deliver_notification_emails`` from mailing a row twice.
"""

from __future__ import annotations

import logging
import smtplib

from specivo.core.config import get_settings
from specivo.core.constants import CELERY_MAX_RETRIES, CELERY_RETRY_DELAY_EMAIL
from specivo.core.locks import beat_lock
from specivo.core.mail_headers import build_message
from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)

_SWEEP_LOCK_KEY = "specivo:sweep_notification_emails"
# Longer than one sweep can take (MAX_BATCHES batches); the lock expires if the worker dies.
_SWEEP_LOCK_TIMEOUT = 300


@celery_app.task(bind=True, max_retries=CELERY_MAX_RETRIES, default_retry_delay=CELERY_RETRY_DELAY_EMAIL)
def send_notification_email(
    self,
    to_email: str,
    subject: str,
    body_html: str,
    body_plain: str | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    """Send a notification email via SMTP.

    *body_plain*, when given, becomes the text part next to the HTML one.
    *headers* are the extra headers from ``specivo.core.mail_headers``
    (threading, ``X-Specivo-*``); mail without them still gets a Message-ID,
    ``Date`` and ``Auto-Submitted``. Retries keep the same Message-ID.

    Retries up to 3 times on transient failures (connection errors, timeouts,
    4xx replies). Permanent failures fail the task at once, and a failure
    after the server accepted the mail is only logged, so it is never sent twice.
    """
    settings = get_settings()

    msg = build_message(
        from_addr=settings.smtp_from,
        to_addr=to_email,
        subject=subject,
        body_html=body_html,
        body_plain=body_plain,
        headers=headers,
    )

    sent = False
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout) as server:
            if settings.smtp_tls:
                import ssl

                server.ehlo()
                server.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                server.login(settings.smtp_user, settings.smtp_password)
            server.sendmail(settings.smtp_from, [to_email], msg.as_string())
            sent = True
    except (smtplib.SMTPException, OSError) as exc:
        if sent:
            # The server accepted the mail; only closing the session failed.
            # Retrying would deliver it a second time.
            logger.warning("Email to %s sent, but closing the SMTP session failed: %s", to_email, exc)
            return
        if not _is_transient(exc):
            logger.error("Failed to send email to %s, not retrying: %s", to_email, exc)
            raise
        logger.warning("Failed to send email to %s: %s", to_email, exc)
        raise self.retry(exc=exc)  # noqa: B904
    logger.info("Notification email sent to %s: %s", to_email, msg["Subject"])


def _is_transient(exc: BaseException) -> bool:
    """Whether a send failure may succeed on retry: a connection problem, a timeout or a 4xx reply.

    Permanent failures (bad credentials, a refused recipient, a rejected
    message, a server that lacks a needed extension) return False.
    """
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [code for code, _message in exc.recipients.values()]
        return bool(codes) and all(400 <= code < 500 for code in codes)
    if isinstance(exc, smtplib.SMTPConnectError | smtplib.SMTPServerDisconnected):
        return True
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= exc.smtp_code < 500
    if isinstance(exc, smtplib.SMTPException):
        return False
    # Socket-level errors: refused or reset connections, timeouts, DNS failures.
    return isinstance(exc, OSError)


@celery_app.task(ignore_result=True)
def deliver_notification_emails(notification_ids: list[int]) -> int:
    """Mail the rows *notification_ids* that are due; returns the number of mails queued.

    Rows another run holds, rows no longer due and rows read in the meantime
    are skipped; the sweeper covers anything this task does not reach.
    """
    sent: int = run_async(_deliver(notification_ids))
    return sent


async def _deliver(notification_ids: list[int]) -> int:
    from specivo.services.notification_email import deliver_due

    async with task_session() as session:
        result = await deliver_due(session, ids=notification_ids, limit=max(1, len(notification_ids)))
        await session.commit()
    return result.sent


@celery_app.task(ignore_result=True)
def sweep_notification_emails() -> int:
    """Mail every notification row whose ``email_due_at`` has passed; returns the number of mails queued."""
    sent: int = run_async(_sweep())
    return sent


async def _sweep() -> int:
    from specivo.services.notification_email import BATCH_SIZE, MAX_BATCHES, deliver_due

    sent = 0
    async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Notification e-mail sweep skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            for _ in range(MAX_BATCHES):
                result = await deliver_due(session, limit=BATCH_SIZE)
                await session.commit()
                sent += result.sent
                if result.stopped or result.selected < BATCH_SIZE:
                    break
    if sent:
        logger.info("Notification e-mail sweep queued %d mail(s)", sent)
    return sent
