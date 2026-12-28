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
from typing import Any

from celery import Task

from specivo.core.config import get_settings
from specivo.core.constants import CELERY_MAX_RETRIES, CELERY_RETRY_DELAY_EMAIL
from specivo.core.locks import beat_lock
from specivo.core.mail_headers import build_message
from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)

_SWEEP_LOCK_KEY = "specivo:sweep_notification_emails"
# Longer than one sweep can take (it starts no batch after SWEEP_BUDGET_SECONDS, 240 s);
# the lock expires if the worker dies.
_SWEEP_LOCK_TIMEOUT = 300


_EMAIL_ARGUMENTS_REPR = "(notification email arguments omitted)"
_EMAIL_KEYWORD_ARGUMENTS_REPR = "{notification email keyword arguments omitted}"


class _NotificationEmailTask(Task):
    """Keep mail headers out of Celery's task event and failure representations."""

    def apply_async(self, args=None, kwargs=None, **options: Any):
        options.update(argsrepr=_EMAIL_ARGUMENTS_REPR, kwargsrepr=_EMAIL_KEYWORD_ARGUMENTS_REPR)
        return super().apply_async(args, kwargs, **options)


class NotificationEmailError(Exception):
    """A send failure whose details may have echoed the reply address or headers."""


@celery_app.task(
    base=_NotificationEmailTask,
    bind=True,
    max_retries=CELERY_MAX_RETRIES,
    default_retry_delay=CELERY_RETRY_DELAY_EMAIL,
)
def send_notification_email(
    self,
    to_email: str,
    subject: str,
    body_html: str,
    body_plain: str | None = None,
    headers: dict[str, str] | None = None,
    *,
    inbound_notice: tuple[int, int, int | None] | None = None,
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

    # Celery's eager execution builds a fresh request without the publish options.
    self.request.argsrepr = _EMAIL_ARGUMENTS_REPR
    self.request.kwargsrepr = _EMAIL_KEYWORD_ARGUMENTS_REPR

    if inbound_notice is not None and not run_async(_notice_still_deliverable(*inbound_notice, to_email=to_email)):
        return

    sent = False
    try:
        msg = build_message(
            from_addr=settings.smtp_from,
            to_addr=to_email,
            subject=subject,
            body_html=body_html,
            body_plain=body_plain,
            headers=headers,
        )
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout) as server:
            if settings.smtp_tls:
                import ssl

                server.ehlo()
                server.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                server.login(settings.smtp_user, settings.smtp_password)
            server.sendmail(settings.smtp_from, [to_email], msg.as_string())
            sent = True
    except Exception as exc:  # noqa: BLE001 - prevent exceptions quoting sensitive headers from escaping
        # Keep the original error for retry classification, outside the except block so Celery
        # cannot chain an SMTP response that quoted the message.
        failure = exc
    else:
        _record_notice_delivery(inbound_notice)
        # Without the subject, which may name a chat only its members know.
        logger.info("Notification email sent to %s", to_email)
        return

    protected = bool(headers)
    if not protected and not isinstance(failure, (smtplib.SMTPException, OSError)):
        raise failure
    error = NotificationEmailError(type(failure).__name__) if protected else failure
    if sent:
        # The server accepted the mail. Retrying would deliver it a second time.
        _record_notice_delivery(inbound_notice)
        logger.warning("Email to %s sent, but closing the SMTP session failed: %s", to_email, error)
        return
    if not _is_transient(failure):
        logger.error("Failed to send email to %s, not retrying: %s", to_email, error)
        raise error
    logger.warning("Failed to send email to %s: %s", to_email, error)
    raise self.retry(exc=error)


async def _notice_still_deliverable(message_id: int, epoch: int, issue_id: int | None, *, to_email: str) -> bool:
    from specivo.services.inbound_mail.notices import still_deliverable

    try:
        async with task_session() as session:
            return await still_deliverable(session, message_id, epoch, issue_id, to_email)
    except Exception as exc:  # noqa: BLE001 - eligibility must fail closed
        logger.warning("Inbound notice %d eligibility check failed (%s)", message_id, type(exc).__name__)
        return False


def _record_notice_delivery(inbound_notice: tuple[int, int, int | None] | None) -> None:
    if inbound_notice is None:
        return
    message_id = inbound_notice[0]

    async def record() -> None:
        from specivo.services.inbound_mail.notices import record_sent

        async with task_session() as session:
            await record_sent(session, message_id)

    try:
        run_async(record())
    except Exception as exc:  # noqa: BLE001 - SMTP already accepted the notice, so do not retry
        logger.warning("Inbound notice %d timestamp could not be saved (%s)", message_id, type(exc).__name__)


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
    """Mail the rows *notification_ids* that still have a mail pending; returns the number of mails queued.

    Rows another run holds and rows read in the meantime are skipped; the
    sweeper covers anything this task does not reach.
    """
    sent: int = run_async(_deliver(notification_ids))
    return sent


async def _deliver(notification_ids: list[int]) -> int:
    from specivo.services.notification_email import deliver_due

    async with task_session() as session:
        result = await deliver_due(session, ids=notification_ids, limit=max(1, len(notification_ids)))
    return result.sent


@celery_app.task(ignore_result=True)
def sweep_notification_emails() -> int:
    """Mail every notification row whose ``email_due_at`` has passed; returns the number of mails queued."""
    sent: int = run_async(_sweep())
    return sent


async def _sweep() -> int:
    from specivo.services.notification_email import sweep

    async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Notification e-mail sweep skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            sent = await sweep(session)
    if sent:
        logger.info("Notification e-mail sweep queued %d mail(s)", sent)
    return sent
