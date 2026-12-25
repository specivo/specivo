"""Security rules of the incoming mail administration.

- whether ``Authentication-Results`` are read is fixed when a message arrives:
  mail with no source (fed in by hand) is not trusted unless asked, and a
  source deleted or changed later does not change it;
- the raw download needs a signed-in browser session, never an API key;
- the message detail never shows a reply token in a recipient address;
- changing a source's header trust, either way, needs a browser session;
- an administrator opening someone else's original mail from a comment is
  audited; the author opening their own is not.
"""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import ValidationError
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.inbound_mail import message_log, storage, tombstones
from specivo.services.inbound_mail.intake import accept
from specivo.services.inbound_mail.settings import AUTH_RESULTS_KEY, AUTHSERV_IDS_KEY
from specivo.services.mail_reply_settings import ADDRESS_TEMPLATE, KEY_GENERATION
from specivo.services.settings_service import SettingsService
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.inbound_mail import build_message, enable_mail_in, run_pipeline
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.fixtures.inbound_mail_http import http_source
from tests.integration.browser_session import browser_headers
from tests.integration.inbound_mail_pages_world import person, project_with_comments

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

TEMPLATE = "replies+{token}@example.org"
TOKEN = "abcdefghijklmnopqrstuvwxyz234567abcdefghijklm"
AUTH_HEADER = ("Authentication-Results", "mx.example.org; dmarc=pass header.from=example.com")


async def _trust_settings(db: AsyncSession) -> None:
    await SettingsService().set_many(db, {AUTHSERV_IDS_KEY: "mx.example.org", AUTH_RESULTS_KEY: "when_present"})
    await enable_mail_in(db)


async def _stored(
    db: AsyncSession, raw: bytes, *, journal_id: int | None = None, envelope_to: list[str] | None = None
) -> InboundMessage:
    sha = hashlib.sha256(raw).hexdigest()
    storage.write_raw(raw, sha)
    row = InboundMessage(
        received_at=utcnow(),
        message_id_hash=hashlib.sha256(raw + b"id").hexdigest(),
        raw_sha256=sha,
        raw_size=len(raw),
        raw_path=storage.file_name(sha),
        envelope_to=envelope_to or [],
        status="processed",
        journal_id=journal_id,
        processed_at=utcnow(),
    )
    db.add(row)
    await db.commit()
    return row


async def _raw_reads(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "inbound_message_raw_read")
    )
    return list((await db.scalars(stmt)).all())


# ---------------------------------------------------------------------------
# Authentication-Results trust
# ---------------------------------------------------------------------------


async def test_mail_fed_in_without_a_source_does_not_trust_authentication_results(db_session: AsyncSession) -> None:
    await _trust_settings(db_session)
    accepted = await accept(db_session, build_message(headers=[AUTH_HEADER]))

    await run_pipeline(db_session, accepted.message_id)

    row = await db_session.get_one(InboundMessage, accepted.message_id, populate_existing=True)
    assert row.trust_auth_results is False
    assert row.auth_results is not None
    assert row.auth_results["trusted"] is False


async def test_mail_fed_in_by_hand_is_trusted_only_when_asked(db_session: AsyncSession) -> None:
    await _trust_settings(db_session)
    accepted = await accept(db_session, build_message(headers=[AUTH_HEADER]), trust_auth_results=True)

    await run_pipeline(db_session, accepted.message_id)

    row = await db_session.get_one(InboundMessage, accepted.message_id, populate_existing=True)
    assert row.auth_results is not None
    assert row.auth_results["trusted"] is True


async def test_deleting_an_untrusted_source_does_not_make_its_waiting_mail_trusted(db_session: AsyncSession) -> None:
    await _trust_settings(db_session)
    minted = await http_source(db_session)
    assert minted.source.trust_auth_results is False
    accepted = await accept(db_session, build_message(headers=[AUTH_HEADER]), source=minted.source)
    await db_session.delete(minted.source)
    await db_session.commit()

    await run_pipeline(db_session, accepted.message_id)

    row = await db_session.get_one(InboundMessage, accepted.message_id, populate_existing=True)
    assert row.source_id is None
    assert row.auth_results is not None
    assert row.auth_results["trusted"] is False


async def test_trusting_a_source_later_does_not_trust_mail_it_already_delivered(db_session: AsyncSession) -> None:
    await _trust_settings(db_session)
    minted = await http_source(db_session)
    accepted = await accept(db_session, build_message(headers=[AUTH_HEADER]), source=minted.source)
    await db_session.execute(
        update(MailSource).where(MailSource.id == minted.source.id).values(trust_auth_results=True)
    )
    await db_session.commit()

    await run_pipeline(db_session, accepted.message_id)

    row = await db_session.get_one(InboundMessage, accepted.message_id, populate_existing=True)
    assert row.auth_results is not None
    assert row.auth_results["trusted"] is False


# ---------------------------------------------------------------------------
# Raw download and recipients in the log
# ---------------------------------------------------------------------------


async def test_an_api_key_or_login_token_cannot_download_raw_mail(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    row = await _stored(db_session, build_message(body=f"Reply to replies+{TOKEN}@example.org\n"))

    resp = await admin_client.get(f"/api/v1/admin/inbound-mail/messages/{row.id}/raw/")

    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")
    assert TOKEN not in resp.text
    assert await _raw_reads(db_session) == []


async def test_a_signed_in_admin_downloads_raw_mail_and_it_is_audited(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    raw = build_message(body="The northern figures look right.\n")
    row = await _stored(db_session, raw)

    resp = await admin_browser_client.get(f"/api/v1/admin/inbound-mail/messages/{row.id}/raw/")

    assert resp.status_code == 200, resp.text
    assert resp.content == raw
    assert resp.headers["content-type"].startswith("message/rfc822")
    assert resp.headers["content-disposition"].startswith("attachment;")
    [audit] = await _raw_reads(db_session)
    assert audit.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]


async def test_the_detail_never_shows_a_reply_token_in_a_recipient(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await SettingsService().set_many(db_session, {ADDRESS_TEMPLATE: TEMPLATE})
    other = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    row = await _stored(
        db_session,
        build_message(),
        envelope_to=[f"replies+{TOKEN}@example.org", f"old-{other}@example.net", "tracker@example.com"],
    )

    resp = await admin_client.get(f"/api/v1/admin/inbound-mail/messages/{row.id}/")

    assert resp.status_code == 200, resp.text
    assert resp.json()["envelope_to"] == ["replies+***@example.org", "old-***@example.net", "tracker@example.com"]
    assert TOKEN not in resp.text
    assert other not in resp.text
    listed = await admin_client.get("/api/v1/admin/inbound-mail/messages/")
    assert listed.status_code == 200, listed.text
    assert TOKEN not in listed.text


@pytest.mark.parametrize(
    ("template", "address", "shown"),
    [
        # The template changed since the mail arrived: an old glued token still never shows.
        ("replies+{token}@example.org", f"reply{TOKEN}@example.org", "***@example.org"),
        ("replies+{token}@example.org", f"Reply{TOKEN.upper()}x9@example.org", "***@example.org"),
        ("replies+{token}@example.org", f"a.reply{TOKEN}z.b@example.org", "a.***.b@example.org"),
        # The template in force renders it: only the token goes.
        ("reply{token}@example.org", f"reply{TOKEN}@example.org", "reply***@example.org"),
        ("replies+{token}@example.org", "tracker@example.com", "tracker@example.com"),
    ],
)
async def test_a_glued_or_old_template_token_is_redacted_too(
    admin_client: AsyncClient, db_session: AsyncSession, template: str, address: str, shown: str
) -> None:
    await SettingsService().set_many(db_session, {ADDRESS_TEMPLATE: template})
    row = await _stored(db_session, build_message(), envelope_to=[address])

    resp = await admin_client.get(f"/api/v1/admin/inbound-mail/messages/{row.id}/")

    assert resp.status_code == 200, resp.text
    assert resp.json()["envelope_to"] == [shown]
    assert TOKEN not in resp.text.lower()


# ---------------------------------------------------------------------------
# Header trust of a source
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("before", "after"), [(False, True), (True, False)])
async def test_changing_header_trust_needs_a_browser_session_either_way(
    admin_client: AsyncClient, db_session: AsyncSession, before: bool, after: bool
) -> None:
    minted = await http_source(db_session)
    sid = minted.source.id
    await db_session.execute(update(MailSource).where(MailSource.id == sid).values(trust_auth_results=before))
    await db_session.commit()

    resp = await admin_client.patch(f"/api/v1/admin/mail-sources/{sid}/", json={"trust_auth_results": after})

    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")
    source = await db_session.get_one(MailSource, sid, populate_existing=True)
    assert source.trust_auth_results is before


async def test_sending_the_same_header_trust_with_a_key_changes_nothing_and_is_allowed(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    minted = await http_source(db_session)

    resp = await admin_client.patch(
        f"/api/v1/admin/mail-sources/{minted.source.id}/", json={"trust_auth_results": False, "name": "Edge MTA"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["trust_auth_results"] is False


async def test_a_signed_in_admin_changes_header_trust(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    minted = await http_source(db_session)

    resp = await admin_browser_client.patch(
        f"/api/v1/admin/mail-sources/{minted.source.id}/", json={"trust_auth_results": True}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["trust_auth_results"] is True


# ---------------------------------------------------------------------------
# A comment's original message
# ---------------------------------------------------------------------------


async def _mail_comment(db: AsyncSession, author: User) -> tuple[Issue, Journal]:
    project = ProjectFactory.build(is_public=False)
    status = StatusFactory.build(name=f"Open {project.key}")
    priority = PriorityFactory.build(name=f"Normal {project.key}")
    db.add_all([project, status, priority])
    await db.flush()
    tracker = TrackerFactory.build(name=f"Task {project.key}", default_status_id=status.id)
    db.add_all([tracker, EnabledModule(project_id=project.id, name="issue_tracking")])
    await db.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        author_id=author.id,
        status_id=status.id,
        priority_id=priority.id,
        tracker_id=tracker.id,
    )
    db.add(issue)
    await db.flush()
    journal = Journal(
        issue_id=issue.id,
        project_id=project.id,
        user_id=author.id,
        notes="Confirmed by mail.",
        sequence=1,
        source="email",
    )
    db.add(journal)
    await db.commit()
    return issue, journal


async def _someone_elses_mail_comment(db: AsyncSession) -> tuple[Issue, Journal, bytes]:
    author = UserFactory.build()
    db.add(author)
    await db.flush()
    issue, journal = await _mail_comment(db, author)
    raw = build_message(body=f"Confirmed by mail. replies+{TOKEN}@example.org\n")
    await _stored(db, raw, journal_id=journal.id)
    return issue, journal, raw


async def test_a_signed_in_admin_opening_someone_elses_original_mail_is_audited(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    issue, journal, raw = await _someone_elses_mail_comment(db_session)

    resp = await admin_browser_client.get(f"/api/v1/issues/{issue.display_key}/journals/{journal.id}/original-message/")

    assert resp.status_code == 200, resp.text
    assert resp.content == raw
    [audit] = await _raw_reads(db_session)
    assert audit.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]


async def test_an_admin_key_or_login_token_cannot_open_someone_elses_original_mail(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    issue, journal, _raw = await _someone_elses_mail_comment(db_session)

    resp = await admin_client.get(f"/api/v1/issues/{issue.display_key}/journals/{journal.id}/original-message/")

    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")
    assert TOKEN not in resp.text
    assert await _raw_reads(db_session) == []


@pytest.mark.parametrize("channel", ["personal_key", "agent_key", "browser"])
async def test_original_mail_requires_a_browser_even_for_the_author(
    client: AsyncClient, agent_client: AsyncClient, db_session: AsyncSession, channel: str
) -> None:
    author = await person(db_session)
    agent = agent_client.state.user
    agent.works_for_id = author.id
    issue, journal, _ = await project_with_comments(db_session, author, [agent])
    raw = build_message(
        to=f"replies+{TOKEN}@example.org",
        headers=[("References", f"<specivo-reply.{TOKEN}@example.org>")],
    )
    await _stored(db_session, raw, journal_id=journal.id)

    if channel == "browser":
        headers = await browser_headers(client, author.login)
    elif channel == "personal_key":
        _, key = await ApiKeyService().create_key(db_session, user_id=author.id, name="Issue reader")
        await db_session.commit()
        headers = {"Authorization": f"Bearer {key}"}
    else:
        headers = {"Authorization": agent_client.headers["Authorization"]}
    issue_url = f"/api/v1/issues/{issue.display_key}/"
    readable = await client.get(issue_url, headers=headers)
    assert readable.status_code == 200, readable.text
    resp = await client.get(f"{issue_url}journals/{journal.id}/original-message/", headers=headers)

    if channel == "browser":
        assert resp.status_code == 200, resp.text
        assert resp.content == raw
    else:
        assert re.search(rb"[a-z2-7]{45,}", resp.content, re.IGNORECASE) is None
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")
    assert await _raw_reads(db_session) == []


# ---------------------------------------------------------------------------
# Audit round 3: settings, tombstone margin, reprocess lock, log robustness
# ---------------------------------------------------------------------------


#: A whole settings body (the API refuses one with a field left out); tests override single fields.
_SETTINGS_BODY: dict[str, object] = {
    "enabled": False,
    "reply_enabled": False,
    "reply_address_template": "",
    "reply_project_default": "off",
    "reply_token_ttl_days": 90,
    "from_match": "required",
    "auth_results": "when_present",
    "authserv_ids": [],
    "rejection_notices": "on",
    "reply_key_generation": 1,
    "reply_key_previous_until": None,
}


async def _put_settings(client: AsyncClient, **values: object):
    return await client.put("/api/v1/admin/inbound-mail/settings/", json=_SETTINGS_BODY | values)


def _field_errors(resp) -> dict[str, str]:
    return resp.json()["errors"][0]["details"]["errors"]


@pytest.mark.parametrize("smtp_from", ["noreply@example.com", "Specivo <NoReply@example.com>"])
async def test_a_template_plus_addressed_into_smtp_from_is_refused(
    admin_browser_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, smtp_from: str
) -> None:
    monkeypatch.setattr(get_settings(), "smtp_from", smtp_from)

    resp = await _put_settings(admin_browser_client, reply_address_template="noreply+{token}@example.com")

    assert resp.status_code == 422, resp.text
    assert "SMTP_FROM" in _field_errors(resp)["reply_address_template"]


async def test_a_token_lifetime_the_log_cannot_outlast_by_two_days_is_refused(
    admin_browser_client: AsyncClient,
) -> None:
    retention = get_settings().mail_in_log_retention_days

    refused = await _put_settings(admin_browser_client, reply_token_ttl_days=retention - 1)
    allowed = await _put_settings(admin_browser_client, reply_token_ttl_days=retention - 2)

    assert refused.status_code == 422, refused.text
    assert "reply_token_ttl_days" in _field_errors(refused)
    assert allowed.status_code == 200, allowed.text


async def test_moving_the_key_generation_back_needs_a_confirmation(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    await SettingsService().set_many(db_session, {KEY_GENERATION: "3"})
    await db_session.commit()

    refused = await _put_settings(admin_browser_client, reply_key_generation=2)
    confirmed = await _put_settings(admin_browser_client, reply_key_generation=2, confirm_generation_jump=True)

    assert refused.status_code == 422, refused.text
    assert "reply_key_generation" in _field_errors(refused)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["reply_key_generation"] == 2


async def test_a_reply_processed_just_over_the_lifetime_ago_still_gets_a_tombstone(db_session: AsyncSession) -> None:
    sender = UserFactory.build()
    db_session.add(sender)
    await db_session.flush()
    now = utcnow()
    # The token was issued on the day before, so it still works until the end of today.
    row = await _stored(db_session, build_message(message_id="<late-reply@mail.example.com>"))
    row.handler, row.sender_user_id = "reply", sender.id
    row.details = {tombstones.DEDUPE_KEY: "c" * 64}
    row.processed_at = now - timedelta(days=90, hours=1)
    await db_session.commit()

    kept = await tombstones.keep_for(db_session, [row.id], ttl_days=90, now=now)
    assert kept == 1
    assert await tombstones.tombstoned(db_session, handler="reply", sender_user_id=sender.id, dedupe_key="c" * 64)
    assert tombstones.expired_statement(ttl_days=90, now=now, batch_size=10) is not None
    await db_session.execute(tombstones.expired_statement(ttl_days=90, now=now, batch_size=10))  # type: ignore[arg-type]
    assert await tombstones.tombstoned(db_session, handler="reply", sender_user_id=sender.id, dedupe_key="c" * 64)


async def test_process_again_rereads_the_row_so_a_purge_in_between_wins(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    row = await _stored(db_session, build_message(message_id="<failed@mail.example.com>"))
    row.status, row.reason = "failed", "pipeline_error"
    await db_session.commit()
    # A purge removes the file after the row was loaded, behind the loaded object's back.
    await db_session.execute(
        update(InboundMessage)
        .where(InboundMessage.id == row.id)
        .values(raw_path=None)
        .execution_options(synchronize_session=False)
    )
    assert row.raw_path is not None  # the loaded object is stale

    with pytest.raises(ValidationError):
        await message_log.reprocess(db_session, row, actor=admin_browser_client.state.user)  # type: ignore[attr-defined]

    assert (await db_session.get_one(InboundMessage, row.id, populate_existing=True)).status == "failed"


async def test_token_shaped_text_is_redacted_in_odd_recipients_and_the_error(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await SettingsService().set_many(db_session, {ADDRESS_TEMPLATE: TEMPLATE})
    row = await _stored(db_session, build_message(), envelope_to=[f"undisclosed {TOKEN}", f"x@{TOKEN}.example.org"])
    row.error = f"SMTP said: unknown user replies+{TOKEN}"
    await db_session.commit()

    resp = await admin_client.get(f"/api/v1/admin/inbound-mail/messages/{row.id}/")

    assert resp.status_code == 200, resp.text
    assert resp.json()["envelope_to"] == ["undisclosed ***", "x@***.example.org"]
    assert TOKEN not in resp.text


async def test_extreme_log_filters_answer_without_a_server_error(admin_client: AsyncClient) -> None:
    far = await admin_client.get("/api/v1/admin/inbound-mail/messages/", params={"until": "9999-12-31"})
    huge = base64.urlsafe_b64encode(f"{utcnow().isoformat()}|{2**70}".encode()).decode().rstrip("=")
    cursor = await admin_client.get("/api/v1/admin/inbound-mail/messages/", params={"cursor": huge})

    assert far.status_code == 200, far.text
    assert cursor.status_code == 422, cursor.text
