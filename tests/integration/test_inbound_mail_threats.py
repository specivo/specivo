"""Adversarial tests for reply by email: one attack per test, the safe outcome asserted.

The threat numbers T1..T22 are those of the wiki page "Reply by Email - Threat Model and
Trust Model". Where the wiki lists user enumeration as T13, the CR/LF header injection
checks below are filed under the same row (they protect what a refusal notice may show).

========  ====================================================================================
Threat    Proved by
========  ====================================================================================
T1        test_inbound_mail_reply.py::test_familiar_headers_without_token_do_not_authorize,
          test_inbound_mail_reply.py::test_from_match_policy
T2        this file: test_own_loop_header_on_a_genuine_reply_is_dropped,
          test_top_most_authentication_results_is_the_one_read,
          test_untrusted_source_ignores_a_trusted_authserv_id;
          test_inbound_mail_reply.py::test_familiar_headers_without_token_do_not_authorize
T3        this file: test_unknown_user_and_bad_mac_take_the_same_path,
          test_a_burst_of_invalid_tokens_is_silent_and_alerts_once;
          test_inbound_mail_reply.py::test_invalid_tokens_are_silent
T4        this file: test_from_is_matched_on_the_address_not_the_display_name,
          test_ambiguous_from_is_refused, test_case_and_plus_alias_variants_of_the_owner_address,
          test_look_alike_sender_domains_are_refused, test_reply_all_by_a_third_party_is_refused;
          test_inbound_mail_reply.py::test_from_match_policy,
          test_inbound_mail_reply.py::test_authentication_results_policy
T5        test_inbound_mail_reply.py::test_retry_and_copy_through_another_source_create_one_comment
T6        this file: test_third_party_reply_to_an_auto_forwarded_notification; manual (checklist 2)
T7        this file: test_a_comment_by_mail_does_not_notify_its_author,
          test_a_notice_carries_no_token_and_is_a_loop_when_ingested_back;
          test_inbound_mail_notices.py::test_notice_reingested_is_a_loop
T8        test_inbound_mail_reply.py::test_classified_mail_with_token_is_silent
T9        test_inbound_mail_reply.py::test_rate_limit_counts_accepted_replies_only,
          test_inbound_mail_http_source_rate_limit.py (source budget)
T10       test_inbound_mail_core.py::test_a_message_over_the_part_limit_is_rejected,
          test_inbound_mail_core.py::test_a_parse_past_its_deadline_is_recorded_as_unparseable,
          test_inbound_mail_core.py::test_an_oversized_message_is_recorded_from_its_headers_only,
          test_inbound_mail_http_source.py::test_a_body_over_the_cap_is_413_by_length_and_while_reading
T11       this file: test_hostile_attachment_names_are_sanitized_and_kept_inside_the_upload_dir,
          test_refused_attachment_types_are_skipped;
          test_inbound_mail_reply.py::test_refused_file_is_skipped_and_notice_goes_to_owner
T12       this file: test_markup_in_a_plain_text_body_is_inert_when_rendered;
          test_inbound_mail_reply.py::test_html_is_reduced_to_plain_text
T13       this file: test_crlf_and_encoded_words_never_reach_notice_headers;
          test_inbound_mail_http_source.py::test_the_answer_does_not_depend_on_the_content,
          test_inbound_mail_reply.py::test_invalid_tokens_are_silent
T14       this file: test_locked_service_and_system_owners_are_refused,
          test_deactivation_kills_old_tokens_for_good;
          test_inbound_mail_reply.py::test_access_is_rechecked_after_notification
T15       test_inbound_mail_reply.py::test_access_is_rechecked_after_notification (removed, role)
T16       test_inbound_mail_reply.py::test_access_is_rechecked_after_notification (private)
T17       this file: test_mail_with_a_private_note_carries_no_reply_address
T18       this file: test_only_a_confirmed_email_change_kills_old_tokens
T19       this file: test_previous_key_generation_has_grace_until_its_deadline,
          test_a_generation_jump_kills_older_tokens_at_once
T20       this file: test_http_source_secret_is_encrypted_and_never_returned_or_audited;
          test_inbound_mail_http_source.py::test_a_rotated_secret_stops_the_old_one_at_once
T21       test_inbound_mail_reply.py::test_logs_and_audit_exclude_mail_content,
          test_inbound_mail_core.py::test_no_message_text_or_address_is_logged
T22       accepted risk (the operator's mailbox provider already reads every notification)
extra     this file: test_redis_outage_fails_open_for_replies_and_silences_notices
manual    pre-release checklist with a real mailbox (wiki "Reply by Email - Testing and Local Setup")
========  ====================================================================================
"""

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import mail_headers, mail_reply_token, secret_box
from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.inbound_mail import InboundMailAlert, InboundMessage, MailSource
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, NotificationKind
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import attachment_service
from specivo.services.email_change_service import EmailChangeService
from specivo.services.inbound_mail import health, registry
from specivo.services.inbound_mail.settings import (
    AUTH_RESULTS_KEY,
    AUTHSERV_IDS_KEY,
    ENABLED_KEY,
    REPLY_ENABLED_KEY,
)
from specivo.services.inbound_mail.sources.delivery import deliver
from specivo.services.inbound_mail.sources.http import SOURCE_SECRET_PURPOSE
from specivo.services.journal_service import JournalService
from specivo.services.mail_reply_settings import (
    ADDRESS_TEMPLATE,
    KEY_GENERATION,
    PREVIOUS_UNTIL,
    get_reply_token_settings,
)
from specivo.services.markdown_service import render_plain_markdown
from specivo.services.permission_service import clear_role_cache
from specivo.services.settings_service import SettingsService
from specivo.services.user_service import UserService
from specivo.testing.inbound_mail import build_reply, ingest, registered_handlers, run_pipeline
from specivo.testing.notification_email import sweep_mail
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, UserFactory
from tests.fixtures.inbound_mail_http import http_source

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("mail_in_storage")]

TEMPLATE = "replies+{token}@example.org"
BODY = "The delivery checklist is ready."
STRANGER = "stranger@example.org"
SERVER = "mx.example.org"
PASS_HEADER = f"{SERVER}; dmarc=pass header.from=example.com"
FAIL_HEADER = f"{SERVER}; dmarc=fail header.from=example.com"
_TOKEN_SHAPE = re.compile(r"[a-z2-7]{45}", re.IGNORECASE)


# ---------------------------------------------------------------------------
# World: a real notification, its real Reply-To and a reply (copied from the reply tests)
# ---------------------------------------------------------------------------


@dataclass
class ReplyWorld:
    db: AsyncSession
    issue: object
    project: Project
    owner: User
    watcher: User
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

    async def keys(self, generation: int = 1) -> mail_reply_token.ReplyTokenKeys:
        base = (await get_reply_token_settings(self.db)).keys
        return mail_reply_token.ReplyTokenKeys(base.secret_key, generation, base.previous_until)

    async def raw_for(self, token: str, **kwargs) -> bytes:
        """The genuine reply, addressed to *token* instead of the notification's own."""
        mail = _mime(self.reply(**kwargs))
        mail.replace_header("To", TEMPLATE.format(token=token))
        return mail.as_bytes()

    def notice_recipients(self) -> list[str]:
        return [call.args[0] for call in self.notice_mail.call_args_list]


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
    owner, watcher = [UserFactory.build() for _ in range(2)]
    db.add_all([status, project, priority, role, owner, watcher])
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
    members = [Member(project_id=project.id, user_id=user.id) for user in (owner, watcher)]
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
        yield ReplyWorld(db, issue, project, owner, watcher, members[0], role, mail[1], mail[4], notice_mail)


def _mime(raw: bytes):
    return BytesParser(policy=policy.default).parsebytes(raw)


def _with_headers(raw: bytes, **headers: str) -> bytes:
    """Replace whole header lines in raw bytes, so values the mail library would refuse can be sent."""
    head, separator, body = raw.partition(b"\n\n")
    kept: list[bytes] = []
    skipping = False
    for line in head.split(b"\n"):
        if line[:1] in {b" ", b"\t"}:
            if not skipping:
                kept.append(line)
            continue
        skipping = line.split(b":", 1)[0].decode().replace("_", "-").lower() in {
            name.replace("_", "-").lower() for name in headers
        }
        if not skipping:
            kept.append(line)
    added = [f"{name.replace('_', '-')}: {value}".encode() for name, value in headers.items()]
    return b"\n".join([*added, *kept]) + separator + body


async def _audits(db: AsyncSession) -> list[SecurityAuditLog]:
    names = ["mail_reply_accepted", "mail_reply_rejected", "access_denied", "attachment_uploaded"]
    return list((await db.scalars(select(SecurityAuditLog).where(SecurityAuditLog.event_type.in_(names)))).all())


def _sent(world: ReplyWorld, index: int = 0):
    """The notice mail as the recipient would receive it."""
    to, subject, html, plain, headers = world.notice_mail.call_args_list[index].args
    return mail_headers.build_message(
        from_addr=get_settings().smtp_from,
        to_addr=to,
        subject=subject,
        body_html=html,
        body_plain=plain,
        headers=headers,
    )


async def _silent_refusal(world: ReplyWorld, row: InboundMessage, reason: str) -> None:
    assert (row.status, row.reason, row.journal_id) == ("rejected", reason, None)
    assert "notice" not in row.details
    world.notice_mail.assert_not_called()
    assert await world.comments() == []


async def _owner_only_refusal(world: ReplyWorld, row: InboundMessage, reason: str) -> None:
    assert (row.status, row.reason, row.journal_id) == ("rejected", reason, None)
    assert row.details["notice"]["to_user_id"] == world.owner.id
    assert world.notice_recipients() == [world.owner.email]
    assert await world.comments() == []


def _all_text(message) -> str:
    parts = [str(value) for _name, value in message.items()]
    parts += [part.get_content() for part in message.walk() if part.get_content_type().startswith("text/")]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# T2: forged headers
# ---------------------------------------------------------------------------


async def test_own_loop_header_on_a_genuine_reply_is_dropped(world):
    row = await world.deliver(world.reply(headers=[("X-Specivo-Loop", mail_headers.instance_id())]))
    assert (row.status, row.reason, row.classification) == ("ignored", "loop", "loop")
    assert row.handler is None and "notice" not in row.details
    world.notice_mail.assert_not_called()
    assert await world.comments() == []
    assert await _audits(world.db) == []
    # Only our own id is a loop signal: another instance's value is just a header.
    other = await world.deliver(
        world.reply(message_id="<other@example.com>", headers=[("X-Specivo-Loop", "elsewhere")])
    )
    assert other.status == "processed"


@pytest.mark.parametrize(
    ("order", "status", "reason", "trust"),
    [
        ("genuine_above_forged", "processed", None, "capability_verified"),
        ("forged_above_genuine", "rejected", "auth_failed", "capability"),
    ],
)
async def test_top_most_authentication_results_is_the_one_read(world, order, status, reason, trust):
    await _settings(world.db, {AUTHSERV_IDS_KEY: SERVER, AUTH_RESULTS_KEY: "when_present"})
    pair = [PASS_HEADER, FAIL_HEADER] if order == "genuine_above_forged" else [FAIL_HEADER, PASS_HEADER]
    raw = world.reply(headers=[("Authentication-Results", value) for value in pair])
    row = await world.deliver(raw)
    assert (row.status, row.reason, row.trust_level) == (status, reason, trust)
    assert len(await world.comments()) == (1 if status == "processed" else 0)


@pytest.mark.parametrize(("mode", "status"), [("when_present", "processed"), ("required", "rejected")])
async def test_untrusted_source_ignores_a_trusted_authserv_id(world, mode, status):
    await _settings(world.db, {AUTHSERV_IDS_KEY: SERVER, AUTH_RESULTS_KEY: mode})
    row = await world.deliver(world.reply(headers=[("Authentication-Results", FAIL_HEADER)]), trust_auth_results=False)
    # The forged dmarc=fail is not read, and a forged dmarc=pass could not upgrade the trust either.
    assert row.status == status
    if status == "processed":
        assert row.trust_level == "capability"
    else:
        assert row.reason == "auth_failed"
    forged_pass = await world.deliver(
        world.reply(message_id="<pass@example.com>", headers=[("Authentication-Results", PASS_HEADER)]),
        trust_auth_results=False,
    )
    assert forged_pass.trust_level != "capability_verified"


# ---------------------------------------------------------------------------
# T3: guessing and enumeration
# ---------------------------------------------------------------------------


async def test_unknown_user_and_bad_mac_take_the_same_path(world, monkeypatch):
    verdicts: list[tuple[int, mail_reply_token.Verdict]] = []
    verify = mail_reply_token.verify

    def spy(token, epoch, *args):
        verdict = verify(token, epoch, *args)
        verdicts.append((epoch, verdict))
        return verdict

    monkeypatch.setattr(mail_reply_token, "verify", spy)
    keys = await world.keys()
    ghost_id = 2**31 - 5
    assert await world.db.get(User, ghost_id) is None
    tampered = world.token[:30] + ("a" if world.token[30] != "a" else "b") + world.token[31:]
    # Correctly signed for a user who does not exist: the MAC passes, the lookup still ends in the same refusal.
    ghost = mail_reply_token.issue(ghost_id, world.issue.id, 0, 0, utcnow().date(), keys)
    assert ghost is not None
    rows = []
    for index, token in enumerate((tampered, ghost)):
        rows.append(await world.deliver(await world.raw_for(token, message_id=f"<guess-{index}@example.com>")))
    assert [(row.status, row.reason, row.handler, row.sender_user_id, row.trust_level) for row in rows] == [
        ("rejected", "token_invalid", "reply", None, None)
    ] * 2
    assert all("notice" not in row.details and row.journal_id is None for row in rows)
    # Both attempts reached verify() once, the unknown user with the dummy epoch.
    assert [verdict for _epoch, verdict in verdicts] == [mail_reply_token.Verdict.BAD_MAC, mail_reply_token.Verdict.OK]
    assert [epoch for epoch, _verdict in verdicts] == [0, 0]
    world.notice_mail.assert_not_called()
    assert await world.comments() == []
    assert await _audits(world.db) == []


async def test_a_burst_of_invalid_tokens_is_silent_and_alerts_once(world, monkeypatch):
    monkeypatch.setattr(health, "PROBE_THRESHOLD", 4)
    admin = UserFactory.build(is_admin=True)
    source = MailSource(kind="imap", name="Guessed mailbox")
    world.db.add_all([admin, source])
    await world.db.commit()
    tampered = world.token[:30] + ("a" if world.token[30] != "a" else "b") + world.token[31:]
    for index in range(9):
        await world.db.refresh(source)
        raw = await world.raw_for(tampered, message_id=f"<burst-{index}@example.com>")
        await _silent_refusal_again(world, await world.deliver(raw, source=source))
    alerts = await world.db.scalars(select(Notification).where(Notification.user_id == admin.id))
    assert [row.kind for row in alerts] == [NotificationKind.SYSTEM]
    assert await world.db.scalar(select(InboundMailAlert.key).where(InboundMailAlert.key == health.PROBE_KEY))


async def _silent_refusal_again(world: ReplyWorld, row: InboundMessage) -> None:
    assert (row.status, row.reason, row.journal_id) == ("rejected", "token_invalid", None)
    assert "notice" not in row.details
    world.notice_mail.assert_not_called()


# ---------------------------------------------------------------------------
# T4 and T6: a leaked reply address in other hands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name_is", ["other_address", "owner_address"])
async def test_from_is_matched_on_the_address_not_the_display_name(world, name_is):
    owner = world.owner.email
    from_header = f'"{STRANGER}" <{owner}>' if name_is == "other_address" else f'"{owner}" <{STRANGER}>'
    row = await world.deliver(_with_headers(world.reply(), From=from_header))
    if name_is == "other_address":
        assert (row.status, row.sender_user_id) == ("processed", world.owner.id)
        assert len(await world.comments()) == 1
    else:
        await _owner_only_refusal(world, row, "sender_mismatch")


@pytest.mark.parametrize("shape", ["two_addresses", "two_headers", "owner_then_group"])
async def test_ambiguous_from_is_refused(world, shape):
    owner = world.owner.email
    raw = world.reply()
    if shape == "two_addresses":
        raw = _with_headers(raw, From=f"{owner}, {STRANGER}")
    elif shape == "owner_then_group":
        raw = _with_headers(raw, From=f"{owner}, Team: {STRANGER};")
    else:
        raw = f"From: {STRANGER}\n".encode() + raw
    await _owner_only_refusal(world, await world.deliver(raw), "sender_mismatch")


@pytest.mark.parametrize("variant", ["upper_case", "plus_alias"])
async def test_case_and_plus_alias_variants_of_the_owner_address(world, variant):
    local, _, domain = world.owner.email.partition("@")
    address = world.owner.email.upper() if variant == "upper_case" else f"{local}+tag@{domain}"
    row = await world.deliver(world.reply(from_addr=address))
    if variant == "upper_case":
        # The address is compared case-insensitively.
        assert (row.status, row.sender_user_id) == ("processed", world.owner.id)
    else:
        # There is no alias folding: a plus-alias is a different address.
        await _owner_only_refusal(world, row, "sender_mismatch")


@pytest.mark.parametrize("variant", ["punycode", "utf8", "suffix", "at_sign_in_name"])
async def test_look_alike_sender_domains_are_refused(world, variant):
    local, _, domain = world.owner.email.partition("@")
    homoglyph = domain.replace("a", "а", 1)  # Cyrillic a
    assert homoglyph != domain
    address = {
        "punycode": f"{local}@{homoglyph.encode('idna').decode()}",
        "utf8": f"{local}@{homoglyph}",
        "suffix": f"{local}@{domain}.example.org",
        "at_sign_in_name": f"{local}@{domain}@example.org",
    }[variant]
    row = await world.deliver(_with_headers(world.reply(), From=f"<{address}>"))
    assert row.status == "rejected" and row.reason == "sender_mismatch"
    assert world.notice_recipients() in ([world.owner.email], [])
    assert await world.comments() == []


async def test_reply_all_by_a_third_party_is_refused(world):
    mail = _mime(world.reply(from_addr="colleague@example.org"))
    cc = mail["To"]
    mail.replace_header("To", "alex.team@example.org")
    mail["Cc"] = str(cc)
    row = await world.deliver(mail.as_bytes())
    await _owner_only_refusal(world, row, "sender_mismatch")
    assert "colleague@example.org" not in str(world.notice_mail.call_args_list[0].args[0])
    assert BODY not in _all_text(_sent(world))


async def test_third_party_reply_to_an_auto_forwarded_notification(world):
    # An automatic forward keeps Reply-To, so the colleague's reply goes to the token address.
    raw = world.reply(from_addr="colleague@example.org", body="I will take this over.")
    row = await world.deliver(raw)
    await _owner_only_refusal(world, row, "sender_mismatch")
    notice = _sent(world)
    assert [a.addr_spec for a in notice["To"].addresses] == [world.owner.email]
    assert "I will take this over." not in _all_text(notice)
    assert world.watcher.email not in str(notice["To"])


# ---------------------------------------------------------------------------
# T7: loops
# ---------------------------------------------------------------------------


async def test_a_comment_by_mail_does_not_notify_its_author(world):
    row = await world.deliver()
    assert row.status == "processed"
    [journal] = await world.comments()
    notified = set(await world.db.scalars(select(Notification.user_id).where(Notification.journal_id == journal.id)))
    assert world.owner.id not in notified and world.watcher.id in notified
    world.notice_mail.reset_mock()
    await sweep_mail(world.db, later=timedelta(hours=3))
    recipients = world.notice_recipients()
    assert world.owner.email not in recipients and world.watcher.email in recipients


async def test_a_notice_carries_no_token_and_is_a_loop_when_ingested_back(world):
    await world.deliver(world.reply(from_addr=STRANGER))
    notice = _sent(world)
    assert notice["Auto-Submitted"] == "auto-replied"
    assert notice["Reply-To"] is None
    text = _all_text(notice)
    assert world.token not in text.lower()
    assert [m for m in _TOKEN_SHAPE.findall(text) if mail_reply_token.parse(m) is not None] == []
    addresses = [str(v) for k, v in notice.items() if k.lower() in {"to", "cc", "reply-to", "from"}]
    references = " ".join(str(notice[name] or "") for name in ("References", "In-Reply-To", "Message-ID"))
    assert mail_reply_token.find_tokens(addresses, references, TEMPLATE) == []
    back = await world.deliver(notice.as_bytes())
    assert (back.status, back.reason) == ("ignored", "loop")
    assert "notice" not in back.details
    assert world.notice_mail.call_count == 1
    assert await world.comments() == []


# ---------------------------------------------------------------------------
# T11: attachments
# ---------------------------------------------------------------------------


def _with_file(world: ReplyWorld, data: bytes, maintype: str, subtype: str, filename: str, message_id: str) -> bytes:
    mail = _mime(world.reply(message_id=message_id))
    mail.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return mail.as_bytes()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../etc/passwd.txt", "passwd.txt"),
        ("..\\..\\windows\\system.txt", "system.txt"),
        ("/etc/cron.d/job.txt", "job.txt"),
        ("a\x00b.txt", "ab.txt"),
        ("report‮txt.exe.txt", "reporttxt.exe.txt"),
        ("n" * 300 + ".txt", None),
    ],
)
async def test_hostile_attachment_names_are_sanitized_and_kept_inside_the_upload_dir(world, tmp_path, name, expected):
    row = await world.deliver(_with_file(world, b"Checklist", "text", "plain", name, "<file@example.com>"))
    assert row.status == "processed"
    [file] = (await world.db.scalars(select(Attachment))).all()
    if expected is None:
        assert len(file.filename) <= 255 and file.filename.endswith(".txt")
    else:
        assert file.filename == expected
    assert not any(char in file.filename for char in "/\\\x00‮")
    stored = attachment_service.AttachmentService().stored_path(file).resolve()
    assert stored.is_relative_to((tmp_path / "uploads").resolve())
    assert stored.read_bytes() == b"Checklist"


@pytest.mark.parametrize(
    ("maintype", "subtype", "filename"),
    [
        ("application", "ms-tnef", "winmail.dat"),
        ("application", "octet-stream", "winmail.dat"),
        ("image", "svg+xml", "logo.svg"),
        ("text", "html", "page.html"),
    ],
)
async def test_refused_attachment_types_are_skipped(world, maintype, subtype, filename):
    row = await world.deliver(
        _with_file(world, b"<svg onload='x()'/>", maintype, subtype, filename, "<skip@example.com>")
    )
    assert row.status == "processed"
    assert len(await world.comments()) == 1
    assert (await world.db.scalars(select(Attachment))).all() == []
    [skipped] = row.details["skipped_attachments"]
    assert skipped["reason"] in {"tnef", "unsupported_type"}
    assert filename not in str(row.details)
    assert world.notice_recipients() == [world.owner.email]


# ---------------------------------------------------------------------------
# T12: markup in the body
# ---------------------------------------------------------------------------


async def test_markup_in_a_plain_text_body_is_inert_when_rendered(world):
    body = "\n\n".join(
        [
            "Checklist <script>alert(1)</script> done",
            "[open](javascript:alert(2)) and [also](JaVaScRiPt:alert(3))",
            '<div onmouseover="alert(4)">raw block</div>',
            "![beacon](http://tracker.example.org/beacon.gif)",
            "<img src=x onerror=alert(5)>",
            '<img src="http://tracker.example.org/raw.gif">',
            '<iframe src="http://example.org"></iframe><style>@import url(http://example.org/x.css)</style>',
        ]
    )
    assert (await world.deliver(world.reply(body=body))).status == "processed"
    [journal] = await world.comments()
    assert "<script>" in journal.notes  # stored as text, made harmless when rendered
    html = str(render_plain_markdown(journal.notes))
    lowered = html.lower()
    for forbidden in (
        "<script",
        "<iframe",
        "<style",
        "<svg",
        "<form",
        "javascript:",
        "alert(",
        "onerror",
        "onmouseover",
    ):
        assert forbidden not in lowered, forbidden
    assert not re.search(r"\son[a-z]+\s*=", lowered)
    # Remote images are not loaded: the renderer turns them into a blocked link.
    for tag in re.findall(r"<img[^>]*>", lowered):
        assert "http" not in tag and "//" not in tag, tag
    assert 'data-testid="external-image-blocked"' in html


# ---------------------------------------------------------------------------
# T13: header injection through the refusal notice
# ---------------------------------------------------------------------------

_INJECTED = "=?utf-8?q?{}=0D=0ABcc=3A_injected=40example.org=0D=0AX-Injected=3A_yes?="


@pytest.mark.parametrize("field", ["subject", "display_name", "both"])
async def test_crlf_and_encoded_words_never_reach_notice_headers(world, field):
    changes = {"From": STRANGER}
    if field in {"subject", "both"}:
        changes["Subject"] = _INJECTED.format("Re=3A_checklist")
    if field in {"display_name", "both"}:
        changes["From"] = f"{_INJECTED.format('Mallory')} <{STRANGER}>"
    await _owner_only_refusal(world, await world.deliver(_with_headers(world.reply(), **changes)), "sender_mismatch")
    notice = _sent(world)
    wire = notice.as_bytes()
    headers = wire.partition(b"\n\n")[0].decode().replace("\r\n", "\n")
    assert "\nBcc:" not in headers and "\nX-Injected:" not in headers
    assert notice["Bcc"] is None and notice["X-Injected"] is None
    assert "injected@example.org" not in wire.decode(errors="replace")
    assert [a.addr_spec for a in notice["To"].addresses] == [world.owner.email]
    assert all("\r" not in str(v) and "\n" not in str(v) for _k, v in notice.items())
    assert world.notice_mail.call_args_list[0].args[4].keys() >= {"Auto-Submitted"}
    sent_headers = world.notice_mail.call_args_list[0].args[4]
    assert all("\r" not in v and "\n" not in v for v in sent_headers.values())


# ---------------------------------------------------------------------------
# T14: accounts that must not act
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["locked", "service_account", "system_principal"])
async def test_locked_service_and_system_owners_are_refused(world, kind):
    if kind == "locked":
        world.owner.locked_until = utcnow() + timedelta(hours=1)
    elif kind == "service_account":
        world.owner.is_service_account = True
    else:
        world.owner.login = "$system"
        world.owner.password_hash = None
    await world.db.commit()
    row = await world.deliver()
    await _silent_refusal(world, row, "user_inactive")
    assert row.details.get("reply_dedupe_key") is not None


async def test_deactivation_kills_old_tokens_for_good(world):
    old = world.reply()
    await UserService().deactivate(world.db, world.owner, reason="test", actor_id=None)
    await world.db.commit()
    await UserService().reactivate(world.db, world.owner, actor_id=None)
    await world.db.commit()
    await world.db.refresh(world.owner)
    assert world.owner.status == "active" and world.owner.mail_reply_epoch >= 1
    await _silent_refusal(world, await world.deliver(old), "token_invalid")
    # An address issued after the reactivation works, so the account itself is fine.
    fresh = mail_reply_token.issue(
        world.owner.id, world.issue.id, 0, world.owner.mail_reply_epoch, utcnow().date(), await world.keys()
    )
    raw = await world.raw_for(fresh, message_id="<fresh@example.com>")
    assert (await world.deliver(raw)).status == "processed"


# ---------------------------------------------------------------------------
# T17: private notes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("owner_may_read", [True, False])
async def test_mail_with_a_private_note_carries_no_reply_address(world, owner_may_read):
    if owner_may_read:
        world.role.permissions = [*world.role.permissions, "view_private_notes"]
        await world.db.commit()
        clear_role_cache(world.db)
    for index, private in enumerate((False, True), start=2):
        world.notice_mail.reset_mock()
        journal = await JournalService().add_comment(world.db, world.issue, world.watcher, f"Follow-up number {index}.")
        journal.is_private = private
        await world.db.commit()
        await sweep_mail(world.db, later=timedelta(hours=index * 2))
        mails = [call.args for call in world.notice_mail.call_args_list if call.args[0] == world.owner.email]
        assert len(mails) == 1, (private, len(mails))
        headers = mails[0][4]
        if not private:
            assert headers.get("Reply-To")  # control: the same setup does issue an address
            continue
        assert "Reply-To" not in headers
        everything = " ".join([*headers.values(), mails[0][2], mails[0][3]])
        assert world.token not in everything.lower()
        assert mail_reply_token.find_tokens([], headers.get("References", ""), TEMPLATE) == []
        assert not [m for m in _TOKEN_SHAPE.findall(everything) if mail_reply_token.parse(m) is not None]
        assert ("Follow-up number 3." in everything) is owner_may_read


# ---------------------------------------------------------------------------
# T18: e-mail change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("confirmed", [False, True])
async def test_only_a_confirmed_email_change_kills_old_tokens(world, confirmed):
    old = world.reply()
    links: list[str] = []
    with patch("specivo.services.email_change_service._send", lambda *a, **kw: links.append(kw["action_url"])):
        await EmailChangeService().request_change(
            world.db, world.owner, new_email="new.owner@example.org", current_password=TEST_PASSWORD, session_id=None
        )
        await world.db.commit()
        assert len(links) == 1
        if confirmed:
            await EmailChangeService().confirm(world.db, links[0].rpartition("token=")[2])
            await world.db.commit()
    row = await world.deliver(old)
    if confirmed:
        await world.db.refresh(world.owner)
        assert world.owner.email == "new.owner@example.org"
        await _silent_refusal(world, row, "token_invalid")
    else:
        assert row.status == "processed" and len(await world.comments()) == 1


# ---------------------------------------------------------------------------
# T19: key generations
# ---------------------------------------------------------------------------


async def test_previous_key_generation_has_grace_until_its_deadline(world):
    await _settings(world.db, {KEY_GENERATION: "2", PREVIOUS_UNTIL: (utcnow() + timedelta(hours=1)).isoformat()})
    assert (await world.deliver(world.reply())).status == "processed"
    await _settings(world.db, {PREVIOUS_UNTIL: (utcnow() - timedelta(minutes=1)).isoformat()})
    after = await world.deliver(world.reply(message_id="<after-grace@example.com>"))
    assert (after.status, after.reason, after.journal_id) == ("rejected", "token_invalid", None)
    assert "notice" not in after.details
    assert len(await world.comments()) == 1


async def test_a_generation_jump_kills_older_tokens_at_once(world):
    # Generation 1 -> 3 with a grace period still open: only N-1 (2) has grace, N-2 (1) has none.
    await _settings(world.db, {KEY_GENERATION: "3", PREVIOUS_UNTIL: (utcnow() + timedelta(hours=1)).isoformat()})
    await _silent_refusal(world, await world.deliver(world.reply()), "token_invalid")
    previous = mail_reply_token.issue(
        world.owner.id, world.issue.id, 0, world.owner.mail_reply_epoch, utcnow().date(), await world.keys(2)
    )
    raw = await world.raw_for(previous, message_id="<previous@example.com>")
    assert (await world.deliver(raw)).status == "processed"


# ---------------------------------------------------------------------------
# T20: source secrets
# ---------------------------------------------------------------------------


async def test_http_source_secret_is_encrypted_and_never_returned_or_audited(admin_browser_client, db_session):
    created = await admin_browser_client.post("/api/v1/admin/mail-sources/", json={"name": "Edge relay"})
    assert created.status_code == 201, created.text
    data = created.json()
    rotated = await admin_browser_client.post(f"/api/v1/admin/mail-sources/{data['id']}/rotate-secret/")
    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.json()["secret"]
    secrets_seen = {data["secret"], new_secret}
    assert len(secrets_seen) == 2

    source = await db_session.scalar(
        select(MailSource).where(MailSource.id == data["id"]).execution_options(populate_existing=True)
    )
    assert source.secret is not None and not (secrets_seen & {source.secret})
    assert all(secret not in source.secret for secret in secrets_seen)
    assert secret_box.decrypt(source.secret, SOURCE_SECRET_PURPOSE) == new_secret

    for url in ("/api/v1/admin/mail-sources/", f"/api/v1/admin/mail-sources/{data['id']}/"):
        shown = await admin_browser_client.get(url)
        assert shown.status_code == 200
        assert not any(secret in shown.text for secret in secrets_seen)
        assert source.secret not in shown.text
    events = ("mail_source_created", "mail_source_secret_rotated")
    rows = (await db_session.scalars(select(SecurityAuditLog).where(SecurityAuditLog.event_type.in_(events)))).all()
    assert {row.event_type for row in rows} == set(events)
    for row in rows:
        text = str(row.details)
        assert not any(secret in text for secret in secrets_seen) and source.secret not in text


# ---------------------------------------------------------------------------
# Redis down
# ---------------------------------------------------------------------------


async def test_redis_outage_fails_open_for_replies_and_silences_notices(world, monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)

    async def down():
        raise RedisConnectionError("Connection refused")

    monkeypatch.setattr("specivo.core.redis.get_redis", down)
    monkeypatch.setattr("specivo.services.inbound_mail.notices.get_redis", down)
    owner_id = world.owner.id
    minted = await http_source(world.db)

    async def through_source(raw: bytes) -> InboundMessage:
        accepted = await deliver(world.db, raw, source_id=minted.source.id)
        await run_pipeline(world.db, accepted.message_id)
        row = await world.db.get_one(InboundMessage, accepted.message_id, populate_existing=True)
        return SimpleNamespace(
            status=row.status, reason=row.reason, details=dict(row.details), notice_sent_at=row.notice_sent_at
        )

    with caplog.at_level(logging.WARNING):
        accepted = await through_source(world.reply())
        refused = await through_source(world.reply(from_addr=STRANGER, message_id="<refused@example.com>"))
    assert "Redis unavailable" in caplog.text  # the limiter was reached and failed open
    assert accepted.status == "processed" and len(await world.comments()) == 1
    assert (refused.status, refused.reason) == ("rejected", "sender_mismatch")
    assert refused.details["notice"]["to_user_id"] == owner_id
    assert refused.notice_sent_at is None
    world.notice_mail.assert_not_called()
