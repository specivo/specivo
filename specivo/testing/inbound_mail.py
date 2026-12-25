"""Test helpers for inbound mail.

In tests nothing reaches Celery: the hand-off after commit
(``process_inbound_message.apply_async``) is patched away by the autouse
``_no_inbound_mail_queue`` fixture, and the rows written in the test's
transaction are invisible to other connections anyway. These helpers run the
intake and the pipeline on the test's own session instead. Use the
``mail_in_storage`` fixture so raw files go to a temporary directory.

- :func:`build_message`: a small, neutral raw message (``example.com``).
- :func:`ingest`: ``accept()`` on the test's session.
- :func:`run_pipeline`: ``process()`` on the test's session.
- :func:`enable_mail_in`: switch incoming mail on (or off) for the test.
- :func:`registered_handlers`: register handlers for the duration of a block.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.inbound_mail import MailSource
from specivo.services.inbound_mail import registry
from specivo.services.inbound_mail.hand_off import wait_for_hand_offs
from specivo.services.inbound_mail.intake import Accepted, accept
from specivo.services.inbound_mail.pipeline import ProcessResult, process
from specivo.services.inbound_mail.registry import InboundHandler
from specivo.services.inbound_mail.settings import ENABLED_KEY
from specivo.services.settings_service import SettingsService

_FIXED_DATE = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def build_message(
    *,
    message_id: str | None = "<msg-1@mail.example.com>",
    from_addr: str = "Alex Doe <alex@example.com>",
    to: str = "tracker@example.com",
    subject: str = "Re: [ACME-1] Login page",
    body: str = "Thanks, that works.\n",
    headers: Sequence[tuple[str, str]] = (),
    date: datetime | None = None,
) -> bytes:
    """A plain-text message as raw bytes. ``message_id=None`` leaves the header out.

    The same arguments give the same bytes (the ``Date`` defaults to a fixed time).
    """
    message = EmailMessage()
    message["From"] = from_addr
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = format_datetime(date or _FIXED_DATE)
    if message_id is not None:
        message["Message-ID"] = message_id
    for name, value in headers:
        message[name] = value
    message.set_content(body)
    return message.as_bytes()


def build_reply(
    notification_subject: str,
    notification_headers: dict[str, str],
    *,
    from_addr: str,
    body: str = "Thanks, that works.",
    message_id: str = "<reply-1@mail.example.com>",
    headers: Sequence[tuple[str, str]] = (),
) -> bytes:
    """Reply as a mail client would, using the rendered notification's headers."""
    return build_message(
        message_id=message_id,
        from_addr=from_addr,
        to=notification_headers["Reply-To"],
        subject=f"Re: {notification_subject}",
        body=body,
        headers=(
            ("In-Reply-To", notification_headers["Message-ID"]),
            ("References", f"{notification_headers['References']} {notification_headers['Message-ID']}"),
            *headers,
        ),
    )


async def ingest(
    session: AsyncSession,
    raw: bytes,
    *,
    source: MailSource | None = None,
    envelope_from: str | None = None,
    envelope_to: Sequence[str] = (),
    trust_auth_results: bool = True,
) -> Accepted:
    """``accept()`` *raw* on *session* (commits), then wait for the patched hand-off.

    Without a *source* the message is fed in by hand, its ``Authentication-Results``
    trusted unless *trust_auth_results* is False (``accept`` itself trusts them only when asked).
    """
    accepted = await accept(
        session,
        raw,
        source=source,
        envelope_from=envelope_from,
        envelope_to=envelope_to,
        trust_auth_results=trust_auth_results,
    )
    wait_for_hand_offs()
    return accepted


async def run_pipeline(session: AsyncSession, message_id: int, *, now: datetime | None = None) -> ProcessResult | None:
    """``process()`` the message on *session*, as the worker would."""
    return await process(session, message_id, now=now)


async def enable_mail_in(session: AsyncSession, enabled: bool = True) -> None:
    """Set the instance switch ``mail_in.enabled`` and commit."""
    await SettingsService().set_many(session, {ENABLED_KEY: "true" if enabled else "false"})
    await session.commit()


@contextmanager
def registered_handlers(*handlers: InboundHandler) -> Iterator[None]:
    """Register *handlers* as core handlers inside the block; the registry is restored afterwards."""
    saved = registry.snapshot()
    try:
        for handler in handlers:
            registry.register_handler(handler)
        yield
    finally:
        registry.restore(saved)


__all__ = [
    "build_message",
    "build_reply",
    "enable_mail_in",
    "ingest",
    "registered_handlers",
    "run_pipeline",
]
