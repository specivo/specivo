"""Turn a verified, currently authorized mail reply into a public issue comment."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast, override

from fastapi import UploadFile
from sqlalchemy import BigInteger, func, literal, select
from starlette.datastructures import Headers

from specivo.core import mail_reply_token, utils
from specivo.core.config import get_settings
from specivo.core.constants import MAX_FILES_PER_COMMENT
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.models.inbound_mail import InboundMessage, InboundReason, InboundStatus
from specivo.models.issue import Issue
from specivo.models.journal import JOURNAL_SOURCE_EMAIL
from specivo.models.project import PROJECT_STATUS_ACTIVE, Project
from specivo.models.user import User
from specivo.services.attachment_policy import attachment_upload_refusal
from specivo.services.attachment_service import attachment_size_limit
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.comment_service import CommentService
from specivo.services.inbound_mail import tombstones
from specivo.services.inbound_mail.attachments import select_attachments
from specivo.services.inbound_mail.auth_results import same_address
from specivo.services.inbound_mail.registry import Claim, HandlerError, InboundHandler, Notice, Outcome
from specivo.services.inbound_mail.reply_text import extract_reply
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.mail_reply_settings import ReplyTokenSettings, get_reply_token_settings
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from email.message import EmailMessage
    from typing import BinaryIO

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.inbound_mail.parsing import ParsedMail

_KEY = "reply"
_DUMMY_EPOCH = 0
_HOUR = timedelta(hours=1)
_COMMENT = CommentService()
_AUDIT = SecurityAuditService()
_NOTICE_ONCE = {InboundReason.FEATURE_OFF, InboundReason.RATE_LIMITED}


@dataclass(slots=True)
class _Reply:
    owner: User
    payload: mail_reply_token.ReplyTokenPayload
    settings: ReplyTokenSettings
    verdict: mail_reply_token.Verdict
    now: datetime
    trust: str = "capability"
    issue: Issue | None = None
    details: dict[str, Any] = field(default_factory=dict)
    skipped_filenames: list[str] = field(default_factory=list)

    def notice(self, template: str) -> Notice:
        return Notice(
            self.owner.id,
            template,
            issue_id=self.payload.issue_id,
            owner_epoch=self.owner.mail_reply_epoch,
            skipped_filenames=tuple(self.skipped_filenames[:MAX_FILES_PER_COMMENT]),
            trust_level=self.trust,
        )


class ReplyHandler(InboundHandler):
    key = _KEY
    priority = 10

    @override
    def claim(self, mail: ParsedMail, message: InboundMessage) -> Claim | None:
        references = " ".join((*mail.headers.values("In-Reply-To"), *mail.headers.values("References")))
        addresses = (*mail.envelope_to, *mail.delivered_to, *mail.to, *mail.cc)
        candidates = mail_reply_token.find_tokens(addresses, references, mail.reply_address_template)
        return Claim({"token": candidates[0][0]}) if candidates else None

    async def core_refusal_notice(
        self, session: AsyncSession, mail: ParsedMail, message: InboundMessage, reason: InboundReason
    ) -> Notice | None:
        claim = self.claim(mail, message)
        if claim is None:
            return None
        reply = await _authenticate(session, claim.data.get("token"))
        if isinstance(reply, Outcome):
            return None
        # The same checks as a reply that is processed: a mail that would be refused for its
        # sender, its authentication or a switch gets no notice and is not attributed to the owner.
        if _check_sender(reply, mail) is not None or await _authorize(session, reply) is not None:
            return None
        return await _notice(session, reply, reason)

    @override
    async def process(self, session: AsyncSession, mail: ParsedMail, message: InboundMessage, claim: Claim) -> Outcome:
        reply = await _authenticate(session, claim.data.get("token"))
        if isinstance(reply, Outcome):
            return reply
        if await _already_handled(session, reply, mail.message_id):
            return Outcome("ignored", reason=InboundReason.DUPLICATE)
        if reason := _check_sender(reply, mail):
            return await _refuse(session, reply, message.id, reason)
        if reason := await _authorize(session, reply):
            return await _refuse(session, reply, message.id, reason)
        issue = reply.issue
        if issue is None or mail.message is None:
            raise HandlerError("An authorized reply needs an issue and a parsed message")
        if await _rate_limited(session, issue, reply.owner):
            return await _refuse(session, reply, message.id, InboundReason.RATE_LIMITED)
        return await _create_comment(session, reply, issue, message.id, mail.message)


async def _authenticate(session: AsyncSession, token: object) -> _Reply | Outcome:
    payload = mail_reply_token.parse(token)
    if payload is None:
        return Outcome("rejected", reason=InboundReason.TOKEN_MALFORMED)
    settings = await get_reply_token_settings(session)
    now = utils.utcnow()
    # Payload ids are unsigned; accept the full range in this lookup without an int4 overflow.
    owner = await session.scalar(
        select(User).where(User.id == literal(payload.user_id, BigInteger)).execution_options(populate_existing=True)
    )
    epoch = owner.mail_reply_epoch if owner is not None else _DUMMY_EPOCH
    verdict = mail_reply_token.verify(token, epoch, now, settings.ttl_days, settings.keys)
    verified = {mail_reply_token.Verdict.OK, mail_reply_token.Verdict.EXPIRED}
    if owner is None or verdict not in verified:
        return Outcome("rejected", reason=InboundReason.TOKEN_INVALID)

    # A verified reply serializes with the owner's other replies and account changes.
    # NO KEY UPDATE permits foreign-key checks (e.g. notifying other owners).
    owner = await session.get(User, owner.id, with_for_update={"key_share": True}, populate_existing=True)
    if owner is None or owner.mail_reply_epoch != epoch:
        return Outcome("rejected", reason=InboundReason.TOKEN_INVALID)
    return _Reply(owner, payload, settings, verdict, now)


def _check_sender(reply: _Reply, mail: ParsedMail) -> InboundReason | None:
    if reply.verdict == mail_reply_token.Verdict.EXPIRED:
        return InboundReason.TOKEN_EXPIRED
    matches = same_address(mail.from_address, reply.owner.email)
    if not matches and reply.settings.from_match == "required":
        return InboundReason.SENDER_MISMATCH
    if not matches and reply.settings.from_match == "warn":
        reply.details["sender_mismatch"] = True

    if reply.settings.auth_results == "off":
        return None
    aligned = mail.auth.trusted and mail.auth.aligned_pass
    # A trusted header must show a pass aligned with the From domain: dmarc=none, a
    # temperror or an SPF pass for the forger's own domain is no proof, and neither is
    # a header from a trusted server that cannot be read. When no trusted header is
    # there, only "required" refuses.
    if mail.auth.unreadable or (mail.auth.trusted and not aligned):
        return InboundReason.AUTH_FAILED
    if reply.settings.auth_results == "required" and not aligned:
        return InboundReason.AUTH_FAILED
    if matches and aligned:
        reply.trust = "capability_verified"
    return None


def _can_act(reply: _Reply) -> bool:
    owner = reply.owner
    return (
        owner.status == "active"
        and not owner.is_service_account
        and not owner.is_system_principal
        and (owner.locked_until is None or owner.locked_until <= reply.now)
    )


async def _authorize(session: AsyncSession, reply: _Reply) -> InboundReason | None:
    if not _can_act(reply):
        return InboundReason.USER_INACTIVE
    if not reply.settings.enabled or not reply.settings.reply_enabled:
        return InboundReason.FEATURE_OFF
    # Hold the issue steady through authorization and the write, including a concurrent move or delete.
    issue_id = await session.scalar(
        select(Issue.id).where(Issue.id == literal(reply.payload.issue_id, BigInteger)).with_for_update(read=True)
    )
    if issue_id is None:
        return InboundReason.ISSUE_UNAVAILABLE
    try:
        issue = await IssueService().get_by_id(session, issue_id, user=reply.owner)
    except NotFoundError:
        return InboundReason.ISSUE_UNAVAILABLE
    project = await session.get(Project, issue.project_id, populate_existing=True)
    if project is None or project.status != PROJECT_STATUS_ACTIVE:
        return InboundReason.ISSUE_UNAVAILABLE
    reply.issue = issue
    if not reply.settings.project_enabled(project.settings):
        return InboundReason.FEATURE_OFF
    if not await check_permission(reply.owner, project.id, Permission.ADD_ISSUE_NOTES, session):
        await _audit_access_denied(session, reply, issue)
        return InboundReason.PERMISSION_DENIED
    return None


def _accepted_replies():
    return (
        InboundMessage.handler == _KEY,
        InboundMessage.status == InboundStatus.PROCESSED,
        InboundMessage.reason.is_(None),
    )


async def _already_handled(session: AsyncSession, reply: _Reply, message_id: str | None) -> bool:
    if message_id is None:
        return False  # Intake handles exact-byte duplicates, including mail without a Message-ID.
    # Record the tuple for verified refusals too, without naming an issue the owner
    # may no longer be allowed to see. The owner's row lock spans this check and commit.
    key = hashlib.sha256(f"{reply.payload.issue_id}:{message_id}".encode()).hexdigest()
    existing = await session.scalar(
        select(InboundMessage.id)
        .where(
            InboundMessage.handler == _KEY,
            InboundMessage.sender_user_id == reply.owner.id,
            InboundMessage.details["reply_dedupe_key"].astext == key,
        )
        .limit(1)
    )
    reply.details["reply_dedupe_key"] = key
    if existing is not None:
        return True
    # The row may be gone with the log retention while the reply address still works.
    return await tombstones.tombstoned(session, handler=_KEY, sender_user_id=reply.owner.id, dedupe_key=key)


async def _rate_limited(session: AsyncSession, issue: Issue, owner: User) -> bool:
    # The generic limiter charges requests immediately. Count only committed replies instead,
    # with both dimensions locked until the comment and its inbound outcome commit.
    await JournalService().lock_issue(session, issue.id)
    cutoff = utils.utcnow() - _HOUR
    recent = (
        select(func.count())
        .select_from(InboundMessage)
        .where(*_accepted_replies(), InboundMessage.processed_at > cutoff)
    )
    settings = get_settings()
    for scope, limit in (
        (InboundMessage.sender_user_id == owner.id, settings.mail_in_reply_user_per_hour),
        (InboundMessage.issue_id == issue.id, settings.mail_in_reply_issue_per_hour),
    ):
        if (await session.scalar(recent.where(scope)) or 0) >= limit:
            return True
    return False


async def _audit_access_denied(session: AsyncSession, reply: _Reply, issue: Issue) -> None:
    async with best_effort_audit(session, AuditEvent.ACCESS_DENIED, issue_id=issue.id, user_id=reply.owner.id):
        await _AUDIT.log_access_denied(
            session,
            reply.owner.id,
            resource="issue",
            resource_id=issue.id,
            project_id=issue.project_id,
            permission=Permission.ADD_ISSUE_NOTES,
        )


async def _audit_outcome(session: AsyncSession, message_id: int, outcome: Outcome) -> None:
    event = AuditEvent.MAIL_REPLY_ACCEPTED if outcome.status == "processed" else AuditEvent.MAIL_REPLY_REJECTED
    async with best_effort_audit(session, event, inbound_message_id=message_id):
        await _AUDIT.log_event(
            session,
            event,
            user_id=outcome.sender_user_id,
            project_id=outcome.project_id,
            resource_type="issue" if outcome.issue_id is not None else None,
            resource_id=outcome.issue_id,
            details={
                "inbound_message_id": message_id,
                "journal_id": outcome.journal_id,
                "reason": outcome.reason,
                "trust_level": outcome.trust_level,
                "sender_mismatch": outcome.details.get("sender_mismatch", False),
            },
        )


async def _notice(session: AsyncSession, reply: _Reply, reason: InboundReason) -> Notice | None:
    if not _can_act(reply) or reply.settings.rejection_notices == "off":
        return None
    if reason in _NOTICE_ONCE:
        previous = select(InboundMessage.id).where(
            InboundMessage.handler == _KEY,
            InboundMessage.sender_user_id == reply.owner.id,
            InboundMessage.reason == reason,
            InboundMessage.details.has_key("notice"),
        )
        if reason == InboundReason.RATE_LIMITED:
            previous = previous.where(InboundMessage.processed_at > utils.utcnow() - _HOUR)
        else:
            project_id = reply.issue.project_id if reply.issue is not None else None
            previous = previous.where(InboundMessage.project_id == project_id)
        if await session.scalar(previous.limit(1)) is not None:
            return None
    return reply.notice(reason)


async def _refuse(session: AsyncSession, reply: _Reply, message_id: int, reason: InboundReason) -> Outcome:
    outcome = Outcome(
        "rejected",
        reason=reason,
        trust_level=reply.trust,
        sender_user_id=reply.owner.id,
        project_id=reply.issue.project_id if reply.issue is not None else None,
        issue_id=reply.issue.id if reply.issue is not None else None,
        notice=await _notice(session, reply, reason),
        details=reply.details,
    )
    await _audit_outcome(session, message_id, outcome)
    return outcome


def _uploads(mail: EmailMessage, stack: ExitStack, reply: _Reply) -> list[UploadFile]:
    limit = attachment_size_limit()
    selected, skipped = select_attachments(mail, max_file_size=limit)
    # Reasons are safe to store. Filenames are uncontrolled mail content.
    refusals = [{"reason": part.reason} for part in skipped]
    reply.skipped_filenames.extend(part.filename for part in skipped[:MAX_FILES_PER_COMMENT])
    uploads = []
    for part in selected:
        file = stack.enter_context(part.open())
        size = file.seek(0, 2)
        file.seek(0)
        if reason := attachment_upload_refusal(part.content_type, size, limit):
            refusals.append({"reason": reason})
            reply.skipped_filenames.append(part.filename)
        else:
            uploads.append(
                UploadFile(
                    cast("BinaryIO", file), filename=part.filename, headers=Headers({"content-type": part.content_type})
                )
            )
    if refusals:
        reply.details["skipped_attachments"] = refusals
    return uploads


async def _create_comment(
    session: AsyncSession, reply: _Reply, issue: Issue, message_id: int, mail: EmailMessage
) -> Outcome:
    extracted = extract_reply(mail, issue_key=issue.display_key, issue_subject=issue.subject)
    # The mention matcher sees Markdown source, including blockquotes. Preserve the visible @.
    notes = "\n".join(
        line.replace("@", "@\u200b") if line.lstrip().startswith(">") else line for line in extracted.text.split("\n")
    )
    with ExitStack() as rollback:
        try:
            with ExitStack() as uploads_stack:
                uploads = _uploads(mail, uploads_stack, reply)
                if not notes and not uploads:
                    return await _refuse(session, reply, message_id, InboundReason.EMPTY_REPLY)
                async with session.begin_nested():
                    saved = await _COMMENT.create(
                        session, issue, reply.owner, notes, uploads, source=JOURNAL_SOURCE_EMAIL
                    )
                    rollback.callback(_COMMENT.discard_files, saved.added)
        except ValidationError:
            return await _refuse(session, reply, message_id, InboundReason.INVALID_CONTENT)
        outcome = Outcome(
            "processed",
            trust_level=reply.trust,
            sender_user_id=reply.owner.id,
            project_id=issue.project_id,
            issue_id=issue.id,
            journal_id=saved.journal.id,
            notice=(
                reply.notice("skipped_attachments")
                if "skipped_attachments" in reply.details and reply.settings.rejection_notices == "on"
                else None
            ),
            details=reply.details,
            on_rollback=partial(_COMMENT.discard_files, saved.added) if saved.added else None,
        )
        await _audit_outcome(session, message_id, outcome)
        # Keep cleanup armed until the handler has an outcome the pipeline can take ownership of.
        rollback.pop_all()
        return outcome
