"""Deliver feedback only to the verified owner of a committed inbound outcome."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from sqlalchemy import update

from specivo.core import mail_headers
from specivo.core import notification_templates as tpl
from specivo.core.config import get_settings
from specivo.core.constants import MAX_FILES_PER_COMMENT
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import recipient_locale
from specivo.core.redis import get_redis
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage, InboundReason, InboundStatus, MailClassification
from specivo.models.user import User
from specivo.services.inbound_mail import parse_guard, storage
from specivo.services.inbound_mail.attachments import safe_filename
from specivo.services.inbound_mail.auth_results import normalize_domain
from specivo.services.inbound_mail.classify import classify_delivery
from specivo.services.inbound_mail.parsing import HEADER_BLOCK_MAX, ParsedMail, header_block
from specivo.services.inbound_mail.settings import load_mail_in_settings
from specivo.services.issue_service import IssueService
from specivo.services.notification_email import can_be_mailed
from specivo.services.notification_email_payload import issue_url, render_email

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.services.inbound_mail.registry import Notice

logger = logging.getLogger(__name__)

_SKIPPED = "skipped_attachments"
#: The longest refused file name a notice shows.
_SHOWN_FILENAME_MAX = 60
# Text a mail client would turn into a link: a scheme (``mailto:``, ``https:``), an address, or a www. host.
# (``safe_filename`` already keeps only what follows the last slash.) A bare domain such as
# ``invoice.zip`` still gets through: some clients link names whose extension is also a top-level domain.
_LINK_LIKE = re.compile(r"@|\bwww\.|\b[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_TEXTS = {
    InboundReason.TOKEN_EXPIRED: tpl.INBOUND_NOTICE_TOKEN_EXPIRED,
    InboundReason.SENDER_MISMATCH: tpl.INBOUND_NOTICE_SENDER_MISMATCH,
    InboundReason.AUTH_FAILED: tpl.INBOUND_NOTICE_AUTH_FAILED,
    InboundReason.FEATURE_OFF: tpl.INBOUND_NOTICE_FEATURE_OFF,
    InboundReason.ISSUE_UNAVAILABLE: tpl.INBOUND_NOTICE_ISSUE_UNAVAILABLE,
    InboundReason.PERMISSION_DENIED: tpl.INBOUND_NOTICE_PERMISSION_DENIED,
    InboundReason.RATE_LIMITED: tpl.INBOUND_NOTICE_RATE_LIMITED,
    InboundReason.EMPTY_REPLY: tpl.INBOUND_NOTICE_EMPTY_REPLY,
    InboundReason.INVALID_CONTENT: tpl.INBOUND_NOTICE_INVALID_CONTENT,
    InboundReason.TOO_LARGE: tpl.INBOUND_NOTICE_TOO_LARGE,
    InboundReason.MAX_ATTEMPTS: tpl.INBOUND_NOTICE_FAILED,
    _SKIPPED: tpl.INBOUND_NOTICE_SKIPPED_ATTACHMENTS,
}

# Reserve both rolling limits together. A denied attempt consumes neither limit.
# Redis time is shared by workers, and the message id makes reservation idempotent.
_RESERVE = """
local now = redis.call('TIME')
local micros = tonumber(now[1]) * 1000000 + tonumber(now[2])
local cutoff = string.format('%.0f', micros - 3600000000)
local key = KEYS[1]
redis.call('ZREMRANGEBYSCORE', key, '-inf', string.format('%.0f', micros - 86400000000))
if redis.call('ZSCORE', key, ARGV[1]) or
   redis.call('ZCARD', key) >= tonumber(ARGV[3]) or
   redis.call('ZCOUNT', key, '(' .. cutoff, '+inf') >= tonumber(ARGV[2]) then
    return 0
end
redis.call('ZADD', key, string.format('%.0f', micros), ARGV[1])
redis.call('EXPIRE', key, 86401)
return 1
"""


@dataclass(frozen=True, slots=True)
class _Mail:
    to_email: str
    subject: str
    html: str
    plain: str
    headers: dict[str, str]
    issue_id: int | None


def _notice_template(message: InboundMessage) -> str | None:
    if message.status == InboundStatus.PROCESSED:
        return _SKIPPED
    if message.status == InboundStatus.REJECTED:
        return message.reason
    if message.status == InboundStatus.FAILED and message.reason == InboundReason.MAX_ATTEMPTS:
        return message.reason
    return None


def _eligible(message: InboundMessage, user_id: int) -> bool:
    return (
        message.classification == MailClassification.NORMAL
        and message.trust_level in {"capability", "capability_verified"}
        and message.sender_user_id == user_id
        and message.processed_at is not None
        and message.notice_sent_at is None
        and _notice_template(message) in _TEXTS
    )


async def _recipient(session: AsyncSession, user_id: int, epoch: int) -> User | None:
    if (await load_mail_in_settings(session)).rejection_notices == "off":
        return None
    owner = await session.get(User, user_id, populate_existing=True)
    if owner is None or owner.mail_reply_epoch != epoch or not can_be_mailed(owner):
        return None
    if owner.locked_until is not None and owner.locked_until > utcnow():
        return None
    return owner


async def _reserve(user_id: int, message_id: int) -> bool:
    redis = await get_redis()
    settings = get_settings()
    return bool(
        await redis.eval(
            _RESERVE,
            1,
            f"specivo:inbound-notices:{user_id}",
            str(message_id),
            settings.mail_in_notice_per_hour,
            settings.mail_in_notice_per_day,
        )
    )


async def _visible_issue(session: AsyncSession, issue_id: int | None, owner: User) -> Issue | None:
    if issue_id is not None:
        try:
            return await IssueService().get_by_id(session, issue_id, user=owner)
        except NotFoundError:
            pass
    return None


def _shown_filename(raw: str) -> str:
    """A refused file's name as a notice lists it: short, and never something a mail client turns into a link."""
    name = safe_filename(raw, limit=_SHOWN_FILENAME_MAX)
    return safe_filename(None) if _LINK_LIKE.search(name) else name


def _render(message: InboundMessage, notice: Notice, owner: User, issue: Issue | None) -> _Mail:
    with recipient_locale(owner.language):
        if issue is None:
            subject = str(tpl.INBOUND_NOTICE_SUBJECT)
            headers = {
                "X-Auto-Response-Suppress": "All",
                "X-Specivo-Loop": mail_headers.instance_id(),
            }
        else:
            subject = mail_headers.issue_email_subject(issue.display_key, issue.subject)
            headers = mail_headers.notification_headers(
                issue_id=issue.id,
                issue_key=issue.display_key,
                project_key=issue.project_key,
                event_type="inbound_notice",
            )
        headers["Auto-Submitted"] = "auto-replied"
        # Only the domain of the refused sender: the local part and any display text are the sender's
        # own words, and the owner's mail client would show them inside mail from this instance.
        sender = normalize_domain(message.from_address, idn=True) or ""
        if notice.template == InboundReason.SENDER_MISMATCH and not sender:
            sentence = str(tpl.INBOUND_NOTICE_SENDER_UNKNOWN)
        else:
            sentence = _TEXTS[notice.template].format(sender=sender)
        filenames = (
            [_shown_filename(name) for name in notice.skipped_filenames[:MAX_FILES_PER_COMMENT]]
            if notice.template == _SKIPPED
            else []
        )
        context = {
            "sentence": sentence,
            "issue_key": issue.display_key if issue is not None else None,
            "url": issue_url(issue.display_key) if issue is not None else None,
            "filenames": filenames,
        }
        return _Mail(
            owner.email,
            subject,
            render_email("inbound_notice.html", **context),
            render_email("inbound_notice.txt", **context),
            headers,
            issue.id if issue is not None else None,
        )


async def _prepare(session: AsyncSession, message: InboundMessage, notice: Notice, epoch: int) -> _Mail | None:
    if not _eligible(message, notice.to_user_id) or notice.template != _notice_template(message):
        return None
    owner = await _recipient(session, notice.to_user_id, epoch)
    if owner is None or not await _reserve(owner.id, message.id):
        return None
    issue = (
        None
        if notice.template == InboundReason.ISSUE_UNAVAILABLE
        else await _visible_issue(
            session,
            notice.issue_id,
            owner,
        )
    )
    return _render(message, notice, owner, issue)


async def send_notice(session: AsyncSession, message: InboundMessage, notice: Notice) -> None:
    """Check a committed outcome and hand off a notice outside its transaction."""
    from specivo.tasks.notifications import send_notification_email

    message_id, epoch = message.id, notice.owner_epoch
    if epoch is None:
        return
    try:
        # Keep the read-only transaction local to the eligibility and render checks.
        async with session.begin():
            mail = await _prepare(session, message, notice, epoch)
        if mail is not None:
            await asyncio.to_thread(
                send_notification_email.delay,
                mail.to_email,
                mail.subject,
                mail.html,
                mail.plain,
                mail.headers,
                inbound_notice=(message_id, epoch, mail.issue_id),
            )
    except Exception as exc:  # noqa: BLE001 - a notice failure must never retry the outcome or log mail data
        logger.warning("Inbound notice %d dropped (%s)", message_id, type(exc).__name__)


async def _oversized_headers(raw: bytes) -> ParsedMail | None:
    """Read only a complete, bounded header block for an oversized refusal."""
    headers = header_block(raw)
    if len(headers) >= HEADER_BLOCK_MAX or len(headers) == len(raw):
        return None
    return await parse_guard.parse_with_deadline(headers + b"\r\n\r\n")


async def _verify_core_refusal(
    session: AsyncSession, message: InboundMessage, mail: ParsedMail, reason: InboundReason
) -> Notice | None:
    from specivo.services.inbound_mail.handlers.reply import ReplyHandler

    settings = await load_mail_in_settings(session)
    if not settings.enabled or settings.rejection_notices == "off":
        return None
    mail, classification = await classify_delivery(session, mail, message, settings)
    if not classification.is_normal:
        return None
    mail = replace(mail, reply_address_template=settings.reply_address_template)
    notice = await ReplyHandler().core_refusal_notice(session, mail, message, reason)
    if notice is not None:
        message.classification = MailClassification.NORMAL
        message.trust_level = notice.trust_level
        message.auth_results = mail.auth.to_json()
        message.sender_user_id = notice.to_user_id
        message.details = {**message.details, "notice": {"to_user_id": notice.to_user_id, "template": notice.template}}
    return notice


async def send_core_refusal(
    session: AsyncSession,
    message_id: int,
    reason: InboundReason,
    *,
    raw: bytes | None = None,
    raw_path: str | None = None,
    mail: ParsedMail | None = None,
) -> None:
    """Verify headers for a refusal the core already committed. No verified owner means silence."""
    try:
        if raw_path is not None:
            raw = await asyncio.to_thread(storage.read_raw_prefix, raw_path, limit=HEADER_BLOCK_MAX + 4)
        if raw is not None:
            mail = await _oversized_headers(raw)
        if mail is None:
            return
        async with session.begin():
            message = await session.get_one(InboundMessage, message_id)
            if message.reason != reason or message.processed_at is None:
                return
            notice = await _verify_core_refusal(session, message, mail, reason)
        if notice is not None:
            await send_notice(session, message, notice)
    except Exception as exc:  # noqa: BLE001 - optional feedback must never change the committed refusal
        logger.warning("Inbound notice %d dropped (%s)", message_id, type(exc).__name__)


async def still_deliverable(
    session: AsyncSession, message_id: int, epoch: int, issue_id: int | None, to_email: str
) -> bool:
    """Recheck the registered address and revocation when a queued notice reaches SMTP."""
    message = await session.get(InboundMessage, message_id)
    if message is None or message.sender_user_id is None or not _eligible(message, message.sender_user_id):
        return False
    owner = await _recipient(session, message.sender_user_id, epoch)
    if owner is None or owner.email != to_email:
        return False
    return issue_id is None or await _visible_issue(session, issue_id, owner) is not None


async def record_sent(session: AsyncSession, message_id: int) -> None:
    """Record SMTP acceptance without changing the inbound outcome."""
    await session.execute(
        update(InboundMessage)
        .where(InboundMessage.id == message_id, InboundMessage.notice_sent_at.is_(None))
        .values(notice_sent_at=utcnow())
    )
    await session.commit()
