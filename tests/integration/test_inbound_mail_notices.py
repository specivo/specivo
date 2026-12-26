"""Refusal notices exercise intake, the reply handler, and outbound mail."""

import asyncio
import smtplib
from contextlib import asynccontextmanager
from datetime import timedelta
from email.utils import parseaddr
from unittest.mock import patch

import pytest

from specivo.core import i18n, mail_headers
from specivo.core.config import get_settings
from specivo.core.exceptions import ValidationError
from specivo.core.redis import get_redis
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage
from specivo.services.inbound_mail import intake, notices, parsing, pipeline
from specivo.services.inbound_mail.registry import Notice
from specivo.services.inbound_mail.settings import (
    AUTH_RESULTS_KEY,
    AUTHSERV_IDS_KEY,
    FROM_MATCH_KEY,
    REJECTION_NOTICES_KEY,
    REPLY_ENABLED_KEY,
)
from specivo.services.journal_service import JournalService
from specivo.services.mail_reply_settings import TTL_DAYS
from specivo.services.notification_email_payload import issue_url
from specivo.services.permission_service import clear_role_cache
from specivo.tasks import notifications
from specivo.testing.inbound_mail import ingest, run_pipeline
from tests.integration.test_inbound_mail_reply import _mime, _settings
from tests.integration.test_inbound_mail_reply import world as world

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("mail_in_storage")]

FROM = "other@example.com"
# A sender-mismatch notice names only the domain of the refused sender.
FROM_SHOWN = "example.com"
REPLY_TO = "reply-elsewhere@example.com"
RETURN_PATH = "bounces@example.com"
SENDER = "sender@example.com"
BODY = "Private reply body that must never appear in a notice."


def _reply(world, **kwargs):
    return _mime(
        world.reply(
            **{"from_addr": FROM, "body": BODY, **kwargs},
            headers=[("Reply-To", REPLY_TO), ("Return-Path", RETURN_PATH), ("Sender", SENDER)],
        )
    )


def _sent(world):
    [call] = world.notice_mail.call_args_list
    to, subject, html, plain, headers = call.args
    return mail_headers.build_message(
        from_addr=get_settings().smtp_from,
        to_addr=to,
        subject=subject,
        body_html=html,
        body_plain=plain,
        headers=headers,
    )


async def _prepare(world, reason, monkeypatch):
    settings = {FROM_MATCH_KEY: "off"}
    if reason == "sender_mismatch":
        settings[FROM_MATCH_KEY] = "required"
    if reason == "auth_failed":
        settings[AUTH_RESULTS_KEY] = "required"
    if reason == "token_expired":
        settings[TTL_DAYS] = "1"
        monkeypatch.setattr("specivo.core.utils.utcnow", lambda: utcnow() + timedelta(days=3))
    if reason == "feature_off":
        settings[REPLY_ENABLED_KEY] = "false"
    if reason == "issue_unavailable":
        await world.db.delete(world.member)
    if reason == "permission_denied":
        world.role.permissions = ["view_issues"]
    if reason == "rate_limited":
        monkeypatch.setattr(get_settings(), "mail_in_reply_user_per_hour", 1)
    if reason == "invalid_content":

        async def reject_comment(*args, **kwargs):
            raise ValidationError("Invalid comment", field="notes")

        monkeypatch.setattr(JournalService, "add_comment", reject_comment)
    if reason == "too_large":
        monkeypatch.setattr(intake, "max_message_bytes", lambda: 1024)
    if reason == "max_attempts":

        async def fail_comment(*args, **kwargs):
            raise RuntimeError("Temporary comment failure")

        monkeypatch.setattr(JournalService, "add_comment", fail_comment)
        monkeypatch.setattr(pipeline, "MAX_ATTEMPTS", 2)
    await _settings(world.db, settings)
    clear_role_cache(world.db)
    if reason == "rate_limited":
        assert (await world.deliver(_reply(world, message_id="<initial@example.com>").as_bytes())).status == "processed"


@pytest.mark.parametrize(
    ("reason", "sentence"),
    [
        ("token_expired", "Your reply address has expired."),
        ("sender_mismatch", f"Your reply was refused because it came from {FROM_SHOWN}."),
        ("auth_failed", "Your reply did not pass email authentication."),
        ("feature_off", "Reply by email is turned off."),
        ("issue_unavailable", "The issue is no longer available to you."),
        ("permission_denied", "You no longer have permission to comment on this issue."),
        ("rate_limited", "You have reached the limit for replies by email."),
        ("empty_reply", "Your reply did not contain a comment or an accepted attachment."),
        ("invalid_content", "Your reply could not be added because its content was invalid."),
        ("too_large", "Your reply was too large to process."),
        ("max_attempts", "Your reply could not be processed, so please comment on the web."),
        ("skipped_attachments", "Your comment was added with the following attachments skipped."),
    ],
)
async def test_every_notice_goes_only_to_the_verified_owner(world, reason, sentence, monkeypatch):
    await _prepare(world, reason, monkeypatch)
    world.owner.language = "th"
    await world.db.commit()
    raw = _reply(world, body="> " + BODY if reason == "empty_reply" else BODY)
    if reason == "too_large":
        raw.set_content(BODY * 100)
    if reason == "skipped_attachments":
        for index in range(21):
            raw.add_attachment(
                b"Private file contents",
                maintype="text",
                subtype="html",
                filename=f"../file-{index}-" + "a" * 280 + ".html",
            )
    languages = []
    expected = []
    gettext = i18n.gettext

    def translate(message):
        if message.replace("{sender}", FROM_SHOWN) != sentence:
            return gettext(message)
        languages.append(i18n.get_locale())
        text = f"Translated for the recipient. {message}" if reason == "empty_reply" else gettext(message)
        # The notice is in the owner's language: expect the sentence as the th catalogue gives it.
        expected.append(text.replace("{sender}", FROM_SHOWN))
        return text

    monkeypatch.setattr(i18n, "gettext", translate)
    if reason == "too_large":
        accepted = await ingest(world.db, raw.as_bytes())
        assert accepted.too_large
        row = await world.db.get_one(InboundMessage, accepted.message_id)
    else:
        row = await world.deliver(raw.as_bytes())
    if reason == "max_attempts":
        assert (row.status, row.reason) == ("failed", "handler_error")
        world.notice_mail.assert_not_called()
        await run_pipeline(world.db, row.id, now=utcnow() + timedelta(hours=1))
        await world.db.refresh(row)
    assert (row.reason or "skipped_attachments") == reason
    notice = _sent(world)
    assert world.notice_mail.call_args.args[0] == world.owner.email
    assert [address.addr_spec for address in notice["To"].addresses] == [world.owner.email]
    incoming_addresses = {parseaddr(raw[name])[1] for name in ("From", "Reply-To", "Return-Path", "Sender")}
    assert len(incoming_addresses) == 4 and world.owner.email not in incoming_addresses
    assert languages == ["th"]
    plain = notice.get_body(preferencelist=("plain",)).get_content()
    html = notice.get_body(preferencelist=("html",)).get_content()
    assert len(expected) == 1 and expected[0] in plain and expected[0] in html
    if reason == "empty_reply":
        assert "Translated for the recipient." in plain and "Translated for the recipient." in html
    assert BODY not in plain and BODY not in html and not list(notice.iter_attachments())
    assert str(raw["Subject"]) not in plain and world.token not in plain + html
    if reason == "issue_unavailable":
        assert world.issue.display_key not in str(notice)
        assert world.issue.subject not in str(notice)
    else:
        assert world.issue.display_key in plain and f"/issue/{world.issue.display_key}/" in html
        assert notice["In-Reply-To"] == notice["References"] == mail_headers.issue_thread_root(world.issue.id)
    if reason == "sender_mismatch":
        assert FROM not in plain + html and "mailto:" not in html
    if reason == "skipped_attachments":
        names = [line for line in plain.splitlines() if line.startswith("file-")]
        assert len(names) == 20 and all(len(name) <= 60 and name.endswith(".html") for name in names)
        assert all(fragment not in plain + html for fragment in ("../", "Private file contents", "file-20-"))


@pytest.mark.parametrize("keep_loop_header", [True, False])
async def test_notice_reingested_is_a_loop(world, keep_loop_header):
    await world.deliver(_reply(world).as_bytes())
    sent = _sent(world)
    assert sent["Auto-Submitted"] == "auto-replied"
    assert sent["X-Auto-Response-Suppress"] == "All"
    assert sent["X-Specivo-Loop"] == mail_headers.instance_id()
    assert sent["Reply-To"] is None and "specivo-reply." not in sent["References"]
    if not keep_loop_header:
        del sent["X-Specivo-Loop"]
    row = await world.deliver(sent.as_bytes())
    assert (row.status, row.reason, row.classification) == ("ignored", "loop", "loop")
    assert row.details["classified_by"] == ("x_specivo_loop" if keep_loop_header else "own_message_id")
    world.notice_mail.assert_called_once()


@pytest.mark.parametrize("window", ["hour", "day"])
async def test_notice_limits_drop_mail_but_commit_outcomes(world, window):
    redis = await get_redis()
    key = f"specivo:inbound-notices:{world.owner.id}"
    count = 6 if window == "hour" else 12
    for index in range(count):
        if window == "day" and index and index % 3 == 0:
            for member in await redis.zrange(key, 0, -1):
                await redis.zincrby(key, -3_601_000_000, member)
        row = await world.deliver(_reply(world, message_id=f"<notice-{index}@example.com>").as_bytes())
        assert (row.status, row.reason) == ("rejected", "sender_mismatch")
        assert row.notice_sent_at is None
    assert world.notice_mail.call_count == (3 if window == "hour" else 10)


async def test_switch_drops_notices_and_keeps_outcome(world):
    await _settings(world.db, {REJECTION_NOTICES_KEY: "off"})
    row = await world.deliver(_reply(world).as_bytes())
    assert (row.status, row.reason, row.notice_sent_at) == ("rejected", "sender_mismatch", None)
    world.notice_mail.assert_not_called()


async def test_publish_failure_leaves_committed_outcome(world):
    def fail(*args, **kwargs):
        assert not world.db.in_transaction()
        raise OSError("Broker unavailable")

    world.notice_mail.side_effect = fail
    row = await world.deliver(_reply(world).as_bytes())
    world.notice_mail.assert_called_once()
    assert (row.status, row.reason, row.notice_sent_at) == ("rejected", "sender_mismatch", None)
    assert await run_pipeline(world.db, row.id) is None


@pytest.mark.parametrize("delivery", ["success", "failure", "revoked", "disabled", "hidden"])
async def test_smtp_success_alone_marks_notice_sent(world, delivery, monkeypatch):
    row = await world.deliver(_reply(world).as_bytes())
    assert row.notice_sent_at is None
    [call] = world.notice_mail.call_args_list
    loop = asyncio.get_running_loop()

    @asynccontextmanager
    async def session():
        yield world.db

    monkeypatch.setattr(notifications, "task_session", session)
    monkeypatch.setattr(notifications, "run_async", lambda coro: asyncio.run_coroutine_threadsafe(coro, loop).result())
    if delivery == "revoked":
        world.owner.mail_reply_epoch += 1
        await world.db.commit()
    if delivery == "disabled":
        await _settings(world.db, {REJECTION_NOTICES_KEY: "off"})
    if delivery == "hidden":
        await world.db.delete(world.member)
        await world.db.commit()
        clear_role_cache(world.db)
    with patch.object(notifications.smtplib, "SMTP") as smtp:
        smtp_session = smtp.return_value.__enter__.return_value
        if delivery == "failure":
            smtp_session.sendmail.side_effect = smtplib.SMTPDataError(550, b"Rejected")
            with pytest.raises(notifications.NotificationEmailError):
                await asyncio.to_thread(notifications.send_notification_email, *call.args, **call.kwargs)
        else:
            await asyncio.to_thread(notifications.send_notification_email, *call.args, **call.kwargs)
        if delivery in {"revoked", "disabled", "hidden"}:
            smtp.assert_not_called()
        else:
            assert smtp_session.sendmail.call_args.args[1] == [world.owner.email]
    await world.db.refresh(row)
    assert (row.notice_sent_at is not None) is (delivery == "success")
    assert (row.status, row.reason) == ("rejected", "sender_mismatch")


@pytest.mark.parametrize("kind", ["malformed", "oversized_without_token", "final_without_token", "no_address"])
async def test_no_notice_when_owner_cannot_be_verified_or_mailed(world, kind, monkeypatch):
    raw = _reply(world)
    if kind in {"malformed", "oversized_without_token", "final_without_token"}:
        raw.replace_header("To", "replies+invalid@example.org" if kind == "malformed" else "tracker@example.org")
        del raw["References"]
    if kind == "oversized_without_token":
        monkeypatch.setattr(intake, "max_message_bytes", lambda: 1024)
        raw.set_content(BODY * 100)
    if kind == "final_without_token":

        async def fail_parse(*args, **kwargs):
            raise OSError("Read failed")

        monkeypatch.setattr(pipeline, "_load", fail_parse)
        monkeypatch.setattr(pipeline, "MAX_ATTEMPTS", 1)
    if kind == "no_address":
        world.owner.email = ""
        await world.db.commit()
    accepted = await ingest(world.db, raw.as_bytes())
    await run_pipeline(world.db, accepted.message_id)
    row = await world.db.get_one(InboundMessage, accepted.message_id)
    assert row.notice_sent_at is None
    world.notice_mail.assert_not_called()


@pytest.mark.parametrize("classification", ["normal", "loop"])
async def test_limit_reduced_after_intake_checks_only_the_stored_headers(world, monkeypatch, classification):
    mail = _reply(world, from_addr=world.owner.email, body=BODY * 100)
    if classification == "loop":
        mail["X-Specivo-Loop"] = mail_headers.instance_id()
    accepted = await ingest(world.db, mail.as_bytes())
    monkeypatch.setattr(pipeline, "max_message_bytes", lambda: 1024)
    result = await run_pipeline(world.db, accepted.message_id)
    assert (result.status, result.reason) == ("rejected", "too_large")
    if classification == "normal":
        assert _sent(world)["To"].addresses[0].addr_spec == world.owner.email
    else:
        world.notice_mail.assert_not_called()


async def test_notice_rate_limiter_failure_is_silent(world, monkeypatch):
    async def unavailable():
        raise OSError("Rate limiter unavailable")

    monkeypatch.setattr("specivo.services.inbound_mail.notices.get_redis", unavailable)
    row = await world.deliver(_reply(world).as_bytes())
    world.notice_mail.assert_not_called()
    assert (row.status, row.reason, row.notice_sent_at) == ("rejected", "sender_mismatch", None)


@pytest.mark.parametrize("guard", ["class", "trust", "recipient", "switch", "ignored"])
async def test_delivery_service_guards_a_committed_notice_request(world, monkeypatch, guard):
    async def hold(*args):
        return None

    with monkeypatch.context() as patch_pipeline:
        patch_pipeline.setattr(notices, "send_notice", hold)
        row = await world.deliver(_reply(world).as_bytes())
    recipient = world.owner
    if guard == "class":
        row.classification = "bounce"
    if guard == "trust":
        row.trust_level = "verified_sender"
    if guard == "ignored":
        row.status = "ignored"
    if guard == "recipient":
        recipient = world.watcher
    if guard == "switch":
        await _settings(world.db, {REJECTION_NOTICES_KEY: "off"})
    await world.db.commit()
    await notices.send_notice(
        world.db, row, Notice(recipient.id, "sender_mismatch", owner_epoch=recipient.mail_reply_epoch)
    )
    world.notice_mail.assert_not_called()


async def test_notice_for_ambiguous_from_uses_generic_sender_text(world):
    mail = _reply(world, from_addr=f"{FROM}, {SENDER}")
    row = await world.deliver(mail.as_bytes())
    assert row.reason == "sender_mismatch"
    notice = _sent(world)
    plain = notice.get_body(preferencelist=("plain",)).get_content()
    assert "it did not identify a single sender" in plain
    assert FROM not in plain and SENDER not in plain


async def test_notices_show_no_sender_words_a_mail_client_would_link(world, monkeypatch):
    """The refused sender appears as its domain only, and a refused file name never as a link."""
    await _settings(world.db, {FROM_MATCH_KEY: "off"})
    raw = _reply(world, body=BODY)
    raw.add_attachment(
        b"x", maintype="text", subtype="html", filename="Reset your password at https://evil.example/reset.html"
    )
    for name in ("see www.evil.example.html", "mailto:help@evil.example.html", "support@evil.example.html"):
        raw.add_attachment(b"x", maintype="text", subtype="html", filename=name)
    await world.deliver(raw.as_bytes())
    plain = _sent(world).get_body(preferencelist=("plain",)).get_content()
    assert "evil.example" not in plain and "www." not in plain and "@" not in plain.replace(world.owner.email, "")
    # The only link left is the issue's own address.
    assert [line for line in plain.splitlines() if "://" in line] == [issue_url(world.issue.display_key)]

    world.notice_mail.reset_mock()
    await _settings(world.db, {FROM_MATCH_KEY: "required"})
    long_local = "click.here.to.verify.your.account." + "x" * 40
    mismatch = _reply(world, message_id="<mismatch@example.com>")
    mismatch.replace_header("From", f"Support Desk <{long_local}@lookalike.example>")
    await world.deliver(mismatch.as_bytes())
    notice = _sent(world)
    text = "".join(notice.get_body(preferencelist=(kind,)).get_content() for kind in ("plain", "html"))
    assert "lookalike.example" in text
    assert long_local not in text and "Support Desk" not in text


@pytest.mark.parametrize("cut", ["header_prefix", "header_block"])
async def test_an_oversized_message_read_only_to_its_headers_still_gets_its_notice(world, monkeypatch, cut):
    """HTTP and IMAP keep only the start of an oversized message: with the blank line, the block is known complete."""
    await _settings(world.db, {FROM_MATCH_KEY: "required"})
    monkeypatch.setattr(intake, "max_message_bytes", lambda: 1024)
    full = _reply(world, from_addr=world.owner.email, body=BODY * 100).as_bytes()
    start = parsing.header_prefix(full) if cut == "header_prefix" else parsing.header_block(full)
    accepted = await intake.accept(world.db, start, size=len(full), trust_auth_results=True)
    row = await world.db.get_one(InboundMessage, accepted.message_id)
    assert (row.status, row.reason) == ("rejected", "too_large")
    if cut == "header_prefix":
        assert _sent(world)["To"].addresses[0].addr_spec == world.owner.email
        assert row.sender_user_id == world.owner.id
    else:
        # A block without its blank line may be cut off: no notice, and nobody is named.
        world.notice_mail.assert_not_called()
        assert row.sender_user_id is None


@pytest.mark.parametrize("refusal", ["foreign_from", "dmarc_fail", "reply_off"])
async def test_a_core_refusal_runs_the_reply_checks_before_its_notice(world, monkeypatch, refusal):
    """An oversized forgery with a leaked token is neither answered nor attributed to the owner."""
    settings = {FROM_MATCH_KEY: "required", AUTHSERV_IDS_KEY: "mx.example.org"}
    if refusal == "reply_off":
        settings[REPLY_ENABLED_KEY] = "false"
    await _settings(world.db, settings)
    monkeypatch.setattr(intake, "max_message_bytes", lambda: 1024)
    sender = FROM if refusal == "foreign_from" else world.owner.email
    mail = _reply(world, from_addr=sender, body=BODY * 100)
    if refusal == "dmarc_fail":
        mail["Authentication-Results"] = "mx.example.org; dmarc=fail header.from=example.com"
    accepted = await ingest(world.db, mail.as_bytes())
    row = await world.db.get_one(InboundMessage, accepted.message_id)
    assert (row.status, row.reason) == ("rejected", "too_large")
    world.notice_mail.assert_not_called()
    assert (row.sender_user_id, row.trust_level, row.notice_sent_at) == (None, None, None)


async def test_a_core_refusal_records_the_trust_the_reply_checks_established(world, monkeypatch):
    await _settings(world.db, {FROM_MATCH_KEY: "required", AUTHSERV_IDS_KEY: "mx.example.org"})
    monkeypatch.setattr(intake, "max_message_bytes", lambda: 1024)
    mail = _reply(world, from_addr=world.owner.email, body=BODY * 100)
    mail["Authentication-Results"] = "mx.example.org; dmarc=pass header.from=example.com"
    accepted = await ingest(world.db, mail.as_bytes())
    row = await world.db.get_one(InboundMessage, accepted.message_id)
    assert _sent(world)["To"].addresses[0].addr_spec == world.owner.email
    assert (row.sender_user_id, row.trust_level) == (world.owner.id, "capability_verified")
    assert row.auth_results["aligned_pass"] is True
