"""Replies to actual notifications, run through intake and the worker pipeline."""

from dataclasses import dataclass
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import mail_headers, mail_reply_token
from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import EnabledModule, Project
from specivo.models.reaction import Mention
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import attachment_service
from specivo.services.email_change_service import EmailChangeService
from specivo.services.inbound_mail import pipeline, registry
from specivo.services.inbound_mail.retention import purge_inbound_mail
from specivo.services.inbound_mail.settings import (
    AUTH_RESULTS_KEY,
    AUTHSERV_IDS_KEY,
    ENABLED_KEY,
    FROM_MATCH_KEY,
    REPLY_ENABLED_KEY,
    TOKEN_TTL_MAX_DAYS,
)
from specivo.services.journal_service import JournalService
from specivo.services.mail_reply_revocation import bump_mail_reply_epoch
from specivo.services.mail_reply_settings import ADDRESS_TEMPLATE, KEY_GENERATION, TTL_DAYS
from specivo.services.markdown_service import render_plain_markdown
from specivo.services.permission_service import clear_role_cache
from specivo.services.settings_service import SettingsService
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.inbound_mail import build_reply, ingest, registered_handlers, run_pipeline
from specivo.testing.notification_email import sweep_mail
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, UserFactory

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("mail_in_storage")]

TEMPLATE = "replies+{token}@example.org"
BODY = "The delivery checklist is ready."
SENDER = "alternate@example.com"


@dataclass
class ReplyWorld:
    db: AsyncSession
    issue: Issue
    project: Project
    owner: User
    watcher: User
    bystanders: tuple[User, User]
    member: Member
    role: Role
    subject: str
    headers: dict[str, str]
    notice_mail: MagicMock

    @property
    def reply_address(self) -> str:
        return parseaddr(self.headers["Reply-To"])[1]

    @property
    def token(self) -> str:
        [(token, _source)] = mail_reply_token.find_tokens([self.reply_address], "", TEMPLATE)
        return token

    def reply(self, **kwargs) -> bytes:
        return build_reply(self.subject, self.headers, **{"from_addr": self.owner.email, "body": BODY, **kwargs})

    async def deliver(self, raw: bytes | None = None, **kwargs) -> InboundMessage:
        accepted = await ingest(self.db, self.reply() if raw is None else raw, **kwargs)
        await run_pipeline(self.db, accepted.message_id)
        return await self.db.get_one(InboundMessage, accepted.message_id, populate_existing=True)

    async def comments(self) -> list[Journal]:
        return list((await self.db.scalars(select(Journal).where(Journal.source == "email"))).all())


async def _settings(db: AsyncSession, values: dict[str, str]) -> None:
    await SettingsService().set_many(db, values)
    await db.commit()


@pytest.fixture
async def world(db_session, monkeypatch, tmp_path):
    db = db_session
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path / "uploads")
    project = ProjectFactory.build(is_public=False, settings={"reply_by_email": True})
    status = StatusFactory.build(name=f"Ready for review {project.key}")
    priority = PriorityFactory.build(name=f"Reply priority {project.key}")
    role = Role(
        name=f"Reply collaborators {project.key}",
        permissions=["view_issues", "add_issue_notes"],
        issues_visibility="all",
    )
    owner, watcher, new_mention, old_mention = [UserFactory.build() for _ in range(4)]
    db.add_all([status, project, priority, role, owner, watcher, new_mention, old_mention])
    await db.flush()
    tracker = TrackerFactory.build(name=f"Reply tracker {project.key}", default_status_id=status.id)
    db.add_all([tracker, EnabledModule(project_id=project.id, name="issue_tracking")])
    await db.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        author_id=watcher.id,
        status_id=status.id,
        priority_id=priority.id,
        tracker_id=tracker.id,
    )
    db.add(issue)
    members = [Member(project_id=project.id, user_id=user.id) for user in (owner, watcher, new_mention, old_mention)]
    db.add_all(members)
    await db.flush()
    db.add_all([MemberRole(member_id=member.id, role_id=role.id) for member in members])
    db.add_all([Watcher(issue_id=issue.id, user_id=user.id) for user in (owner, watcher)])
    await _settings(db, {ENABLED_KEY: "true", REPLY_ENABLED_KEY: "true", ADDRESS_TEMPLATE: TEMPLATE})
    await JournalService().add_comment(db, issue, watcher, "Please confirm the delivery checklist.")
    await db.commit()
    with patch("specivo.tasks.notifications.send_notification_email.delay") as send:
        await sweep_mail(db, later=timedelta(hours=1))
    [mail] = [call.args for call in send.call_args_list if call.args[0] == owner.email]
    with registered_handlers(), patch("specivo.tasks.notifications.send_notification_email.delay") as notice_mail:
        registry.register_core_handlers()
        yield ReplyWorld(
            db,
            issue,
            project,
            owner,
            watcher,
            (new_mention, old_mention),
            members[0],
            role,
            mail[1],
            mail[4],
            notice_mail,
        )


def _mime(raw: bytes):
    return BytesParser(policy=policy.default).parsebytes(raw)


async def _audits(db: AsyncSession):
    statement = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type.in_(
            ["mail_reply_accepted", "mail_reply_rejected", "access_denied", "attachment_uploaded"]
        )
    )
    return list((await db.scalars(only_own_audit_rows(statement))).all())


async def _reject(world: ReplyWorld, row: InboundMessage, reason: str, *, notice: bool = True):
    assert (row.status, row.reason, row.journal_id) == ("rejected", reason, None)
    if notice:
        assert row.details["notice"]["to_user_id"] == world.owner.id
    else:
        assert "notice" not in row.details
        world.notice_mail.assert_not_called()
    assert await world.comments() == []


async def test_real_reply_creates_one_top_level_email_comment_and_notifies_watcher(world):
    row = await world.deliver()
    assert row.status == "processed"
    [journal] = await world.comments()
    assert (journal.user_id, journal.issue_id, journal.reply_to_id, journal.notes) == (
        world.owner.id,
        world.issue.id,
        None,
        BODY,
    )
    assert (row.status, row.handler, row.journal_id, row.trust_level) == (
        "processed",
        "reply",
        journal.id,
        "capability",
    )
    assert (row.sender_user_id, row.project_id, row.issue_id) == (world.owner.id, world.project.id, world.issue.id)
    recipients = await world.db.scalars(select(Notification.user_id).where(Notification.journal_id == journal.id))
    assert set(recipients) == {world.watcher.id}
    [audit] = await _audits(world.db)
    assert (audit.event_type, audit.user_id, audit.project_id) == (
        "mail_reply_accepted",
        world.owner.id,
        world.project.id,
    )
    assert audit.issue_ids == [world.issue.id]


@pytest.mark.parametrize("ttl_at_first_purge", [0, 10])
async def test_restoring_no_expiry_keeps_a_purged_reply_a_duplicate(world, ttl_at_first_purge):
    await _settings(world.db, {TTL_DAYS: "0"})
    raw = world.reply()
    original = await world.deliver(raw)
    assert original.status == "processed"
    original_id = original.id
    purge_at = utcnow() + timedelta(days=max(TOKEN_TTL_MAX_DAYS, get_settings().mail_in_log_retention_days) + 4)

    await _settings(world.db, {TTL_DAYS: str(ttl_at_first_purge)})
    await purge_inbound_mail(world.db, now=purge_at)
    assert await world.db.get(InboundMessage, original_id, populate_existing=True) is None
    await _settings(world.db, {TTL_DAYS: "10"})
    await purge_inbound_mail(world.db, now=purge_at)
    await _settings(world.db, {TTL_DAYS: "0"})

    replay = await ingest(world.db, raw)
    assert replay.message_id != original_id
    with patch("specivo.core.utils.utcnow", return_value=purge_at):
        await run_pipeline(world.db, replay.message_id, now=purge_at)
    row = await world.db.get_one(InboundMessage, replay.message_id, populate_existing=True)
    assert (row.status, row.reason) == ("ignored", "duplicate")
    assert len(await world.comments()) == 1
    assert [audit.event_type for audit in await _audits(world.db)] == ["mail_reply_accepted"]


async def test_familiar_headers_without_token_do_not_authorize(world):
    mail = _mime(world.reply())
    mail.replace_header("To", "tracker@example.org")
    del mail["References"]
    row = await world.deliver(mail.as_bytes())
    assert (row.status, row.reason) == ("ignored", "unmatched")
    assert await world.comments() == []
    world.notice_mail.assert_not_called()


@pytest.mark.parametrize("change", ["tampered", "other_user", "unknown_user", "epoch", "generation", "address_change"])
async def test_invalid_tokens_are_silent(world, change, monkeypatch):
    mail = _mime(world.reply())
    verify_calls = []
    verify = mail_reply_token.verify

    def observe_verify(token, epoch, *args):
        verify_calls.append(epoch)
        return verify(token, epoch, *args)

    monkeypatch.setattr(mail_reply_token, "verify", observe_verify)
    payload = mail_reply_token.parse(world.token)
    if change == "tampered":
        token = world.token[:30] + ("a" if world.token[30] != "a" else "b") + world.token[31:]
        mail.replace_header("To", TEMPLATE.format(token=token))
    if change in {"other_user", "unknown_user"}:
        # Keep the original signature while substituting the owner's id.
        import base64

        token_bytes = bytearray(base64.b32decode(world.token.upper() + "==="))
        replacement = world.watcher.id if change == "other_user" else 2**32 - 1
        token_bytes[2:6] = replacement.to_bytes(4, "big")
        token = base64.b32encode(token_bytes).decode().lower().rstrip("=")
        assert mail_reply_token.parse(token).user_id == replacement != payload.user_id
        mail.replace_header("To", TEMPLATE.format(token=token))
    if change == "epoch":
        await bump_mail_reply_epoch(world.db, world.owner.id)
        await world.db.commit()
    if change == "address_change":
        with patch("specivo.services.email_change_service._send"):
            await EmailChangeService().admin_set_email(world.db, world.owner, SENDER, admin=world.watcher)
        await world.db.commit()
    if change == "generation":
        await _settings(world.db, {KEY_GENERATION: "2"})
    row = await world.deliver(mail.as_bytes())
    await _reject(world, row, "token_invalid", notice=False)
    assert row.sender_user_id is None and row.trust_level is None
    assert await _audits(world.db) == []
    assert verify_calls == [1 if change in {"epoch", "address_change"} else 0]


async def test_expired_reply_requests_notice(world):
    await _settings(world.db, {TTL_DAYS: "1"})
    with patch("specivo.core.utils.utcnow", return_value=utcnow() + timedelta(days=3)):
        await _reject(world, await world.deliver(), "token_expired")
    [audit] = await _audits(world.db)
    assert audit.event_type == "mail_reply_rejected"


@pytest.mark.parametrize("mode", ["required", "warn", "off"])
async def test_from_match_policy(world, mode):
    await _settings(world.db, {FROM_MATCH_KEY: mode})
    row = await world.deliver(world.reply(from_addr=SENDER))
    if mode == "required":
        await _reject(world, row, "sender_mismatch")
    else:
        assert row.status == "processed"
        assert ("sender_mismatch" in row.details) == (mode == "warn")


@pytest.mark.parametrize(
    ("header", "mode", "status", "trust"),
    [
        ("mx.example.org; dmarc=fail header.from=example.com", "when_present", "rejected", "capability"),
        # A trusted header without an aligned pass refuses too: no DMARC record and an SPF pass for the
        # forger's own domain, a temporary error, or a DKIM pass for another domain.
        (
            "mx.example.org; dmarc=none; spf=pass smtp.mailfrom=attacker.example",
            "when_present",
            "rejected",
            "capability",
        ),
        ("mx.example.org; dmarc=pass header.from=evil.test", "when_present", "rejected", "capability"),
        ("mx.example.org; none", "when_present", "rejected", "capability"),
        # A header from our server that cannot be read is no proof either.
        ("mx.example.org; dmarc=pass (unclosed", "when_present", "rejected", "capability"),
        ("mx.example.org; dmarc=pass header.from=example.com\u200b", "when_present", "rejected", "capability"),
        ("mx.example.org; dmarc=none", "required", "rejected", "capability"),
        ("mx.example.org; dmarc=temperror", "when_present", "rejected", "capability"),
        ("mx.example.org; dkim=pass header.d=evil.test", "when_present", "rejected", "capability"),
        ("mx.example.org; dmarc=pass header.from=example.com", "when_present", "processed", "capability_verified"),
        ("mx.example.org; dkim=pass header.d=example.com", "when_present", "processed", "capability_verified"),
        ("other.example.org; dmarc=fail header.from=example.com", "when_present", "processed", "capability"),
        ("other.example.org; dmarc=pass header.from=example.com", "when_present", "processed", "capability"),
        ("other.example.org; dmarc=pass header.from=example.com", "required", "rejected", "capability"),
        ("mx.example.org; dmarc=pass header.from=example.com", "required", "processed", "capability_verified"),
        ("mx.example.org; dmarc=fail header.from=example.com", "off", "processed", "capability"),
    ],
)
async def test_authentication_results_policy(world, header, mode, status, trust):
    await _settings(world.db, {AUTHSERV_IDS_KEY: "mx.example.org", AUTH_RESULTS_KEY: mode})
    row = await world.deliver(world.reply(headers=[("Authentication-Results", header)]))
    assert (row.status, row.trust_level) == (status, trust)
    if status == "rejected":
        await _reject(world, row, "auth_failed")


async def test_an_owner_address_stored_in_another_case_still_matches(world):
    world.owner.email = "Sam@Shared.Example"
    await world.db.commit()
    row = await world.deliver(world.reply(from_addr="sam@shared.example"))
    assert (row.status, row.sender_user_id) == ("processed", world.owner.id)


async def test_a_unicode_look_alike_of_the_owner_address_is_refused(world):
    """A long s folds to s under casefold; a mailbox on the same shared domain must not pass as the owner's."""
    world.owner.email = "sam@shared.example"
    await world.db.commit()
    await _settings(world.db, {AUTHSERV_IDS_KEY: "mx.example.org"})
    header = ("Authentication-Results", "mx.example.org; dmarc=pass header.from=shared.example")
    row = await world.deliver(world.reply(from_addr="\u017fam@shared.example", headers=[header]))
    await _reject(world, row, "sender_mismatch")


async def test_an_aligned_pass_with_another_from_is_logged_but_not_verified(world):
    """Under warn, a pass for the colleague's own domain proves the domain, not the owner."""
    await _settings(world.db, {AUTHSERV_IDS_KEY: "mx.example.org", FROM_MATCH_KEY: "warn"})
    header = ("Authentication-Results", "mx.example.org; dmarc=pass header.from=example.com")
    row = await world.deliver(world.reply(from_addr="colleague@example.com", headers=[header]))
    assert (row.status, row.trust_level) == ("processed", "capability")
    assert row.details.get("sender_mismatch") is True


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("inactive", "user_inactive"),
        ("locked", "user_inactive"),
        ("system", "user_inactive"),
        ("service", "user_inactive"),
        ("removed", "issue_unavailable"),
        ("role", "permission_denied"),
        ("private", "issue_unavailable"),
        ("deleted", "issue_unavailable"),
        ("archived", "issue_unavailable"),
        ("project_off", "feature_off"),
        ("reply_off", "feature_off"),
    ],
)
async def test_access_is_rechecked_after_notification(world, change, reason):
    db = world.db
    if change == "inactive":
        world.owner.status = "deactivated"
    if change == "locked":
        world.owner.locked_until = utcnow() + timedelta(hours=1)
    if change == "system":
        world.owner.login = "$system"
        world.owner.password_hash = None
    if change == "service":
        world.owner.is_service_account = True
    if change == "removed":
        await db.delete(world.member)
    if change == "role":
        world.role.permissions = ["view_issues"]
    if change == "private":
        world.issue.is_private = True
        world.role.issues_visibility = "default"
    if change == "deleted":
        await db.execute(delete(Issue).where(Issue.id == world.issue.id))
    if change == "archived":
        world.project.status = 9
    if change == "project_off":
        world.project.settings = {"reply_by_email": False}
    if change == "reply_off":
        await _settings(db, {REPLY_ENABLED_KEY: "false"})
    await db.commit()
    clear_role_cache(db)
    await _reject(world, await world.deliver(), reason, notice=reason != "user_inactive")
    if change == "role":
        assert {audit.event_type for audit in await _audits(db)} == {"access_denied", "mail_reply_rejected"}


@pytest.mark.parametrize(
    ("name", "limit"),
    [("mail_in_reply_user_per_hour", 1), ("mail_in_reply_issue_per_hour", 1)],
)
async def test_rate_limit_counts_accepted_replies_only(world, monkeypatch, name, limit):
    monkeypatch.setattr(get_settings(), name, limit)
    empty = await world.deliver(world.reply(body="", message_id="<empty@example.com>"))
    await _reject(world, empty, "empty_reply")
    assert (await world.deliver()).status == "processed"
    for index in range(2):
        excess = await world.deliver(world.reply(message_id=f"<excess-{index}@example.com>"))
        assert (excess.status, excess.reason) == ("rejected", "rate_limited")
        assert ("notice" in excess.details) == (index == 0)
    assert len(await world.comments()) == 1


async def test_only_attachment_creates_comment(world):
    mail = _mime(world.reply(body="> Quoted only"))
    mail.add_attachment(b"Checklist", maintype="text", subtype="plain", filename="checklist.txt")
    row = await world.deliver(mail.as_bytes())
    [journal] = await world.comments()
    [file] = (await world.db.scalars(select(Attachment).where(Attachment.container_id == journal.id))).all()
    assert (row.status, journal.notes, file.filename) == ("processed", "", "checklist.txt")
    assert attachment_service.AttachmentService().stored_path(file).read_bytes() == b"Checklist"


async def test_only_quote_is_empty(world):
    await _reject(world, await world.deliver(world.reply(body="> Quoted only")), "empty_reply")


async def test_refused_file_is_skipped_and_notice_goes_to_owner(world):
    mail = _mime(world.reply())
    mail.add_attachment(b"<html>Attachment</html>", maintype="text", subtype="html", filename="checklist.html")
    row = await world.deliver(mail.as_bytes())
    assert row.status == "processed"
    assert row.details["skipped_attachments"][0]["reason"] == "unsupported_type"
    assert row.details["notice"]["to_user_id"] == world.owner.id
    assert len(await world.comments()) == 1
    assert not (await world.db.scalars(select(Attachment))).all()


async def test_html_is_reduced_to_plain_text(world):
    mail = _mime(world.reply())
    mail.set_content('<p onclick="alert(1)">Checklist ready</p><script>doSomething()</script>', subtype="html")
    row = await world.deliver(mail.as_bytes())
    [journal] = await world.comments()
    assert row.status == "processed"
    assert journal.notes == "Checklist ready"
    html = render_plain_markdown(journal.notes)
    assert "Checklist ready" in html
    assert "script" not in html and "onclick" not in html


async def test_quote_mentions_do_not_notify(world):
    person, quoted = world.bystanders
    raw = world.reply(body=f"> Old mention @{quoted.login}\n\nChecklist ready @{person.login}")
    row = await world.deliver(raw)
    [journal] = await world.comments()
    assert row.status == "processed" and "Old mention" in journal.notes
    mentions = await world.db.scalars(select(Mention.user_id).where(Mention.journal_id == journal.id))
    assert list(mentions) == [person.id]


async def test_retry_and_copy_through_another_source_create_one_comment(world):
    sources = [MailSource(kind="imap", name=name) for name in ("Primary mailbox", "Secondary mailbox")]
    world.db.add_all(sources)
    await world.db.commit()
    raw = world.reply()
    first = await world.deliver(raw, source=sources[0])
    first_id = first.id
    retry = await world.deliver(raw, source=sources[0])
    await world.db.refresh(sources[1])
    copy = await world.deliver(b"Received: by relay.example.org\n" + raw, source=sources[1])
    assert first_id == retry.id != copy.id
    assert copy.reason == "duplicate" and "notice" not in copy.details
    assert len(await world.comments()) == 1
    assert len(await _audits(world.db)) == 1


@pytest.mark.parametrize(
    ("header", "classification"),
    [
        (("Auto-Submitted", "auto-replied"), "auto_reply"),
        (("Return-Path", "<>"), "bounce"),
        (("List-Id", "<checklist.example.org>"), "list"),
        (("X-Spam-Flag", "YES"), "spam"),
        (None, "loop"),
    ],
)
async def test_classified_mail_with_token_is_silent(world, header, classification):
    if header is None:
        header = ("X-Specivo-Loop", mail_headers.instance_id())
    row = await world.deliver(world.reply(headers=[header]))
    assert (row.status, row.reason) == ("ignored", classification)
    assert row.handler is None and "notice" not in row.details
    world.notice_mail.assert_not_called()
    assert await world.comments() == []


async def test_reference_fallback_and_envelope_precedence(world):
    mail = _mime(world.reply())
    mail.replace_header("To", "tracker@example.org")
    row = await world.deliver(mail.as_bytes())
    assert row.status == "processed"
    mail.replace_header("Message-ID", "<second@example.com>")
    token = world.token[:30] + ("a" if world.token[30] != "a" else "b") + world.token[31:]
    row = await world.deliver(mail.as_bytes(), envelope_to=[TEMPLATE.format(token=token)])
    assert row.reason == "token_invalid"
    assert len(await world.comments()) == 1


@pytest.mark.parametrize("failure", ["commit", "constraint"])
async def test_failed_outcome_commit_rolls_back_comment_and_file(world, monkeypatch, caplog, tmp_path, failure):
    mail = _mime(world.reply())
    mail.add_attachment(b"Checklist", maintype="text", subtype="plain", filename=world.token + ".txt")
    stored = await ingest(world.db, mail.as_bytes())
    commit = world.db.commit

    async def fail_final_commit():
        if any(isinstance(row, InboundMessage) and row.status == "processed" for row in world.db.dirty):
            raise RuntimeError(f"Synthetic fault containing {BODY} and {world.reply_address}")
        await commit()

    apply = pipeline._apply

    def reject_at_flush(row, outcome):
        apply(row, outcome)
        row.reason = "INVALID CODE"

    with monkeypatch.context() as context, caplog.at_level("DEBUG"):
        if failure == "commit":
            context.setattr(world.db, "commit", fail_final_commit)
        else:
            context.setattr(pipeline, "_apply", reject_at_flush)
        await run_pipeline(world.db, stored.message_id)
    row = await world.db.get_one(InboundMessage, stored.message_id, populate_existing=True)
    assert (row.status, row.journal_id) == ("failed", None)
    assert await world.comments() == []
    assert await _audits(world.db) == []
    assert list((tmp_path / "uploads").iterdir()) == []
    for secret in (BODY, world.token, world.reply_address):
        assert secret not in caplog.text
        assert secret not in (row.error or "")
    result = await run_pipeline(world.db, stored.message_id, now=utcnow() + timedelta(minutes=5))
    assert result.status == "processed"
    assert len(await world.comments()) == 1
    assert len(list((tmp_path / "uploads").iterdir())) == 1


async def test_logs_and_audit_exclude_mail_content(world, caplog):
    mail = _mime(world.reply())
    mail.add_attachment(b"Checklist", maintype="text", subtype="plain", filename=world.reply_address)
    with caplog.at_level("DEBUG"):
        row = await world.deliver(mail.as_bytes())
        rejected = await world.deliver(world.reply(from_addr=SENDER, message_id="<mismatch@example.com>"))
    assert row.status == "processed" and rejected.reason == "sender_mismatch"
    audits = await _audits(world.db)
    assert {audit.event_type for audit in audits} == {
        "mail_reply_accepted",
        "mail_reply_rejected",
        "attachment_uploaded",
    }
    attachment_audit = next(audit for audit in audits if audit.event_type == "attachment_uploaded")
    assert attachment_audit.issue_ids == [world.issue.id]
    for secret in (BODY, world.token, world.reply_address):
        assert secret not in caplog.text
        assert all(secret not in str(audit.details) for audit in audits)


async def test_reference_token_survives_reply_address_template_change(world):
    mail = _mime(world.reply())
    mail.replace_header("To", "tracker@example.org")
    reference = next(ref for ref in world.headers["References"].split() if ref.startswith("<specivo-reply."))
    mail.replace_header("In-Reply-To", reference)
    del mail["References"]
    await _settings(world.db, {ADDRESS_TEMPLATE: ""})
    assert (await world.deliver(mail.as_bytes())).status == "processed"


async def test_invalid_comment_validation_rolls_back_and_requests_notice(world, monkeypatch):
    from specivo.core.exceptions import ValidationError

    async def refuse_comment(*args, **kwargs):
        raise ValidationError("Invalid comment", field="notes")

    monkeypatch.setattr(JournalService, "add_comment", refuse_comment)
    await _reject(world, await world.deliver(), "invalid_content")


async def test_duplicate_is_silent_after_reply_switch_is_turned_off(world):
    raw = world.reply()
    assert (await world.deliver(raw)).status == "processed"
    await _settings(world.db, {REPLY_ENABLED_KEY: "false"})
    duplicate = await world.deliver(b"Received: by relay.example.org\n" + raw)
    assert (duplicate.status, duplicate.reason) == ("ignored", "duplicate")
    assert "notice" not in duplicate.details
    assert len(await world.comments()) == 1


async def test_issue_api_exposes_email_comment_provenance(world, client):
    row = await world.deliver()
    login = await client.post("/api/v1/auth/login/", json={"login": world.owner.login, "password": TEST_PASSWORD})
    assert login.status_code == 200
    response = await client.get(
        f"/api/v1/issues/{world.issue.display_key}/?include=journals",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert response.status_code == 200
    journals = response.json()["journals"]
    assert {journal["source"] for journal in journals} == {"web", "email"}
    assert next(journal for journal in journals if journal["id"] == row.journal_id)["source"] == "email"


async def test_second_copy_of_verified_refusal_does_not_request_another_notice(world):
    raw = world.reply(from_addr=SENDER)
    await _reject(world, await world.deliver(raw), "sender_mismatch")
    duplicate = await world.deliver(b"Received: by relay.example.org\n" + raw)
    assert (duplicate.status, duplicate.reason) == ("ignored", "duplicate")
    assert "notice" not in duplicate.details
    assert len(await _audits(world.db)) == 1


async def test_lost_commit_ack_preserves_file_of_committed_reply(world, monkeypatch):
    mail = _mime(world.reply())
    mail.add_attachment(b"Checklist", maintype="text", subtype="plain", filename="checklist.txt")
    stored = await ingest(world.db, mail.as_bytes())
    commit = world.db.commit

    async def drop_ack():
        processed = any(isinstance(row, InboundMessage) and row.status == "processed" for row in world.db.dirty)
        await commit()
        if processed:
            raise DBAPIError(None, None, RuntimeError("Connection lost after the commit"), connection_invalidated=True)

    monkeypatch.setattr(world.db, "commit", drop_ack)
    await run_pipeline(world.db, stored.message_id)
    row = await world.db.get_one(InboundMessage, stored.message_id, populate_existing=True)
    [journal] = await world.comments()
    [file] = (await world.db.scalars(select(Attachment).where(Attachment.container_id == journal.id))).all()
    assert (row.status, row.journal_id) == ("processed", journal.id)
    assert attachment_service.AttachmentService().stored_path(file).read_bytes() == b"Checklist"
