"""The HTTP mail source: an MTA posts raw mail with the source's bearer secret.

Security first:

- incoming mail switched off, an unknown token and a switched-off source are
  all 404, store nothing and are audited (throttled per address); no or a
  wrong secret (another source's, a rotated one, another scheme) is 401;
- a body over the size cap is 413, by Content-Length and while reading, and
  leaves a metadata-only ``too_large`` row;
- the delivery checks run again on every message: a source switched off, or
  incoming mail switched off, after the caller was let in stores nothing;
- the storage quota and a storage failure are 503 with ``Retry-After`` and
  store nothing, so the MTA keeps the mail;
- the answer never depends on the mail's content;
- neither the token, nor the secret, nor the mail's text is logged.

Then the happy path (202, the envelope recorded, 200 for a duplicate, the
bare URL), the admin API and the ``ingest`` command. Rate limits and the
audit rows of refusals without a known source (their once-a-minute throttle
keys are shared by every test) are in
``test_inbound_mail_http_source_rate_limit.py`` (serial).
"""

from __future__ import annotations

import hashlib
import logging

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.cli import inbound_mail as cli
from specivo.core.config import get_settings
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.inbound_mail import parsing, storage
from specivo.services.inbound_mail.sources.delivery import (
    MailInOffError,
    SourceUnavailableError,
    StorageFullError,
    deliver,
)
from specivo.services.inbound_mail.sources.http import secret_matches
from specivo.testing.inbound_mail import build_message, enable_mail_in, run_pipeline
from tests.fixtures.inbound_mail_http import http_source, post_mail

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

_CANARY = "Lumen Bay warehouse canary 7Q2"
_MB = 1024 * 1024


def _mail(n: int = 1, body: str = f"The northern figures look right. {_CANARY}\n") -> bytes:
    return build_message(message_id=f"<http-{n}@mail.example.com>", body=body)


async def _messages(db: AsyncSession) -> list[InboundMessage]:
    stmt = select(InboundMessage).order_by(InboundMessage.id).execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars().all())


async def _rejections(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = (
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "mail_in_source_rejected")
        .order_by(SecurityAuditLog.id)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _audit(db: AsyncSession, event_type: str) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == event_type).order_by(SecurityAuditLog.id)
    return list((await db.execute(stmt)).scalars().all())


@pytest.fixture
async def mail_on(db_session: AsyncSession) -> None:
    await enable_mail_in(db_session)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


async def test_incoming_mail_off_is_404_and_stores_nothing(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    await enable_mail_in(db_session, enabled=False)

    resp = await post_mail(client, minted.token, _mail(), minted.secret)

    assert resp.status_code == 404, resp.text
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_an_unknown_or_malformed_token_is_404(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    unknown = await post_mail(client, "u" * 43, _mail(1), minted.secret)
    malformed = await post_mail(client, "short", _mail(2), minted.secret)

    assert unknown.status_code == malformed.status_code == 404
    assert unknown.json() == malformed.json()
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_a_switched_off_source_is_404_like_an_unknown_one(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    minted.source.is_active = False
    await db_session.commit()

    resp = await post_mail(client, minted.token, _mail(), minted.secret)
    unknown = await post_mail(client, "u" * 43, _mail(), minted.secret)

    assert resp.status_code == 404
    assert resp.json() == unknown.json()
    assert await _messages(db_session) == []
    [inactive] = [r for r in await _rejections(db_session) if r.details["reason"] == "inactive_source"]
    assert inactive.details["source_id"] == minted.source.id
    assert inactive.resource_id == minted.source.id


@pytest.mark.usefixtures("mail_on")
@pytest.mark.parametrize(
    ("authorization", "reason"),
    [
        (None, "missing_secret"),
        ("Bearer wrong-secret-value", "invalid_secret"),
        ("Basic dXNlcjpwYXNz", "missing_secret"),
        ("Bearer", "missing_secret"),
    ],
)
async def test_no_or_a_wrong_secret_is_401(
    client: AsyncClient, db_session: AsyncSession, authorization: str | None, reason: str
) -> None:
    minted = await http_source(db_session)

    resp = await post_mail(client, minted.token, _mail(), None, authorization=authorization)

    assert resp.status_code == 401, resp.text
    assert resp.json()["errors"][0]["code"] == "invalid_credentials"
    assert await _messages(db_session) == []
    [row] = await _rejections(db_session)
    assert row.details == {"reason": reason, "source_id": minted.source.id}


@pytest.mark.usefixtures("mail_on")
async def test_another_sources_secret_does_not_open_this_one(client: AsyncClient, db_session: AsyncSession) -> None:
    first = await http_source(db_session, "First")
    second = await http_source(db_session, "Second")

    resp = await post_mail(client, first.token, _mail(), second.secret)

    assert resp.status_code == 401
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_a_rotated_secret_stops_the_old_one_at_once(client: AsyncClient, db_session: AsyncSession) -> None:
    from specivo.services.inbound_mail.sources.admin import MailSourceService

    minted = await http_source(db_session)
    new_secret = await MailSourceService().rotate_secret(db_session, minted.source, actor=None)
    await db_session.commit()

    old = await post_mail(client, minted.token, _mail(1), minted.secret)
    new = await post_mail(client, minted.token, _mail(2), new_secret)

    assert (old.status_code, new.status_code) == (401, 202)
    assert len(await _messages(db_session)) == 1


@pytest.mark.usefixtures("mail_on")
async def test_a_body_over_the_cap_is_413_by_length_and_while_reading(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    minted = await http_source(db_session)
    big = _mail(body="x" * (_MB + 10))

    declared = await post_mail(client, minted.token, big, minted.secret)

    async def chunks():
        for start in range(0, len(big), 64 * 1024):
            yield big[start : start + 64 * 1024]

    streamed = await client.post(
        f"/api/v1/mail/inbound/{minted.token}/",
        content=chunks(),
        headers={"Authorization": f"Bearer {minted.secret}", "Content-Type": "message/rfc822"},
    )
    assert declared.status_code == streamed.status_code == 413
    # The log keeps a metadata-only row (the same message twice: one row), never the body.
    [row] = await _messages(db_session)
    assert (row.status, row.reason, row.raw_path) == ("rejected", "too_large", None)
    assert row.raw_size > _MB
    # What is kept is the header block with its blank line, so a refusal notice knows it is complete.
    assert row.raw_sha256 == hashlib.sha256(parsing.header_prefix(big)).hexdigest()


@pytest.mark.usefixtures("mail_on")
async def test_an_invalid_content_length_is_400(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    resp = await client.post(
        f"/api/v1/mail/inbound/{minted.token}/",
        content=b"x",
        headers={"Authorization": f"Bearer {minted.secret}", "Content-Length": "-1"},
    )
    assert resp.status_code in (400, 413)  # the ASGI test transport may refuse it first
    assert await _messages(db_session) == []


# ---------------------------------------------------------------------------
# Delivery checks, read again for every message
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("mail_on")
async def test_a_source_switched_off_after_it_was_loaded_delivers_nothing(db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    await db_session.execute(update(MailSource).where(MailSource.id == minted.source.id).values(is_active=False))
    await db_session.commit()
    db_session.expunge(minted.source)
    minted.source.is_active = True  # what a long-running poller would still hold

    with pytest.raises(SourceUnavailableError):
        await deliver(db_session, _mail(), source_id=minted.source.id)
    assert await _messages(db_session) == []


async def test_incoming_mail_switched_off_delivers_nothing(db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    await enable_mail_in(db_session, enabled=False)

    with pytest.raises(MailInOffError):
        await deliver(db_session, _mail(), source_id=minted.source.id)
    with pytest.raises(MailInOffError):
        await deliver(db_session, _mail(), source_id=None)
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_the_storage_quota_refuses_as_temporary(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_storage_quota_mb", 1)
    minted = await http_source(db_session)
    half = "y" * (600 * 1024)

    first = await post_mail(client, minted.token, _mail(1, body=half), minted.secret)
    second = await post_mail(client, minted.token, _mail(2, body=half), minted.secret)

    assert first.status_code == 202, first.text
    assert second.status_code == 503
    assert second.headers["Retry-After"]
    assert len(await _messages(db_session)) == 1
    with pytest.raises(StorageFullError) as refused:
        await deliver(db_session, _mail(3, body=half), source_id=None)
    assert refused.value.temporary


@pytest.mark.usefixtures("mail_on")
async def test_a_storage_failure_is_503_and_stores_nothing(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    minted = await http_source(db_session)

    def _fail(raw: bytes, raw_sha256: str) -> tuple[str, bool]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(storage, "write_raw", _fail)
    with caplog.at_level(logging.INFO):
        resp = await post_mail(client, minted.token, _mail(), minted.secret)

    assert resp.status_code == 503
    assert resp.json()["errors"][0]["code"] == "storage_failed"
    assert resp.headers["Retry-After"]
    assert await _messages(db_session) == []
    assert minted.secret not in caplog.text
    assert "could not be stored: OSError (errno 28)" in caplog.text


# ---------------------------------------------------------------------------
# Accepted mail
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("mail_on")
async def test_a_message_is_stored_with_its_envelope(
    client: AsyncClient, db_session: AsyncSession, mail_in_storage, caplog: pytest.LogCaptureFixture
) -> None:
    minted = await http_source(db_session)

    with caplog.at_level(logging.DEBUG):
        resp = await post_mail(
            client,
            minted.token,
            _mail(),
            minted.secret,
            envelope_from="bounce-17@lists.example.com",
            envelope_to=["reply+abc@tracker.example.com", "ops@example.com, audit@example.com"],
        )

    assert resp.status_code == 202, resp.text
    assert resp.json() == {"status": "accepted"}
    [row] = await _messages(db_session)
    assert row.source_id == minted.source.id
    assert row.status == "received"
    assert row.envelope_from == "bounce-17@lists.example.com"
    assert row.envelope_to == ["reply+abc@tracker.example.com", "ops@example.com", "audit@example.com"]
    assert (mail_in_storage / row.raw_path).exists()
    # The test client's own request log (httpx) shows the URL; the server logs neither token, secret nor text.
    server_log = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore")))
    for leaked in (minted.token, minted.secret, _CANARY):
        assert leaked not in server_log


@pytest.mark.usefixtures("mail_on")
async def test_a_utf8_envelope_address_is_read_as_utf8(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    resp = await client.post(
        f"/api/v1/mail/inbound/{minted.token}/",
        content=_mail(),
        headers=[
            ("Authorization", f"Bearer {minted.secret}"),
            ("Content-Type", "message/rfc822"),
            ("X-Specivo-Envelope-To", "สมชาย@example.com".encode()),
        ],
    )
    assert resp.status_code == 202, resp.text
    [row] = await _messages(db_session)
    assert row.envelope_to == ["สมชาย@example.com"]


@pytest.mark.usefixtures("mail_on")
async def test_a_redelivery_is_200_duplicate(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)

    first = await post_mail(client, minted.token, _mail(), minted.secret)
    again = await post_mail(client, minted.token, _mail(), minted.secret, bare=True)

    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json() == {"status": "duplicate"}
    assert len(await _messages(db_session)) == 1


@pytest.mark.usefixtures("mail_on")
async def test_the_answer_does_not_depend_on_the_content(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    bodies = [
        _mail(1),
        build_message(message_id="<http-2@mail.example.com>", subject="Re: [NOPE-999] reply+forged@tracker"),
        b"not a mail at all \x00\xff",
    ]
    answers = [await post_mail(client, minted.token, raw, minted.secret) for raw in bodies]
    assert {(a.status_code, a.text) for a in answers} == {(202, '{"status":"accepted"}')}


@pytest.mark.usefixtures("mail_on")
async def test_an_empty_body_is_400_not_a_message(client: AsyncClient, db_session: AsyncSession) -> None:
    # A pipe that forgot --data-binary sends nothing each time: storing that would answer every later
    # empty post "duplicate", and the MTA would drop the real mail.
    minted = await http_source(db_session)
    first = await post_mail(client, minted.token, b"", minted.secret)
    again = await post_mail(client, minted.token, b"", minted.secret)
    assert (first.status_code, again.status_code) == (400, 400)
    assert first.json()["errors"][0]["code"] == "empty_body"
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
@pytest.mark.parametrize("content_type", [None, "application/x-www-form-urlencoded", "application/json"])
async def test_a_body_that_is_not_raw_mail_is_415(
    client: AsyncClient, db_session: AsyncSession, content_type: str | None
) -> None:
    minted = await http_source(db_session)
    headers = {"Authorization": f"Bearer {minted.secret}"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    resp = await client.post(f"/api/v1/mail/inbound/{minted.token}/", content=_mail(), headers=headers)
    assert resp.status_code == 415, resp.text
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_octet_stream_and_parameters_are_accepted(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    for n, content_type in enumerate(("application/octet-stream", "Message/RFC822; charset=utf-8")):
        resp = await client.post(
            f"/api/v1/mail/inbound/{minted.token}/",
            content=_mail(n),
            headers={"Authorization": f"Bearer {minted.secret}", "Content-Type": content_type},
        )
        assert resp.status_code == 202, resp.text


@pytest.mark.usefixtures("mail_on")
async def test_an_unreadable_secret_is_401_and_audited(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    minted.source.secret = "not-a-secret-box-token"
    await db_session.commit()

    resp = await post_mail(client, minted.token, _mail(), minted.secret)

    assert resp.status_code == 401
    [row] = await _rejections(db_session)
    assert row.details == {"reason": "secret_unreadable", "source_id": minted.source.id}


@pytest.mark.usefixtures("mail_on")
async def test_a_redelivery_is_not_refused_for_the_quota(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_storage_quota_mb", 1)
    raw = _mail(body="z" * (700 * 1024))
    first = await deliver(db_session, raw, source_id=None)
    # The quota is now too full for these bytes again, but they are already stored: a duplicate, not a refusal.
    again = await deliver(db_session, raw, source_id=None)
    assert again.duplicate and again.message_id == first.message_id


async def test_secret_comparison() -> None:
    assert secret_matches("abc", "abc")
    assert not secret_matches("abc", "abd")
    assert not secret_matches("abc", "ab")
    assert not secret_matches("abc", "สวัสดี")


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------


async def test_an_admin_creates_lists_changes_rotates_and_deletes_a_source(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    created = await admin_browser_client.post("/api/v1/admin/mail-sources/", json={"name": "  Postfix pipe  "})
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["name"] == "Postfix pipe"
    assert data["kind"] == "http"
    assert data["is_active"] is True
    assert data["url"].endswith(f"/api/v1/mail/inbound/{data['token']}/")
    assert len(data["secret"]) >= 32
    source_id = data["id"]

    listed = await admin_browser_client.get("/api/v1/admin/mail-sources/")
    assert listed.status_code == 200
    [entry] = [s for s in listed.json() if s["id"] == source_id]
    assert "token" not in entry
    assert "secret" not in entry
    assert data["secret"] not in listed.text
    assert data["token"] not in listed.text
    shown = await admin_browser_client.get(f"/api/v1/admin/mail-sources/{source_id}/")
    assert shown.status_code == 200
    assert data["secret"] not in shown.text

    patched = await admin_browser_client.patch(
        f"/api/v1/admin/mail-sources/{source_id}/", json={"name": "Edge MTA", "is_active": False}
    )
    assert patched.status_code == 200, patched.text
    assert (patched.json()["name"], patched.json()["is_active"]) == ("Edge MTA", False)

    rotated = await admin_browser_client.post(f"/api/v1/admin/mail-sources/{source_id}/rotate-secret/")
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["secret"] != data["secret"]

    deleted = await admin_browser_client.delete(f"/api/v1/admin/mail-sources/{source_id}/")
    assert deleted.status_code == 204
    assert (await admin_browser_client.get(f"/api/v1/admin/mail-sources/{source_id}/")).status_code == 404

    for event in ("mail_source_created", "mail_source_updated", "mail_source_secret_rotated", "mail_source_deleted"):
        [row] = await _audit(db_session, event)
        assert row.resource_id == source_id
        assert row.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]
        assert data["secret"] not in str(row.details)
        assert data["token"] not in str(row.details)
    [updated] = await _audit(db_session, "mail_source_updated")
    assert updated.details["changes"] == ["name", "is_active"]


async def test_deleting_a_source_keeps_its_messages(
    admin_client: AsyncClient, db_session: AsyncSession, client: AsyncClient
) -> None:
    await enable_mail_in(db_session)
    minted = await http_source(db_session)
    assert (await post_mail(client, minted.token, _mail(), minted.secret)).status_code == 202

    resp = await admin_client.delete(f"/api/v1/admin/mail-sources/{minted.source.id}/")

    assert resp.status_code == 204
    [row] = await _messages(db_session)
    assert row.source_id is None


async def test_a_login_token_cannot_mint_or_reopen_a_source(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    minted = await http_source(db_session)
    sid = minted.source.id

    refused = [
        await admin_client.post("/api/v1/admin/mail-sources/", json={"name": "minted by a token"}),
        await admin_client.post(f"/api/v1/admin/mail-sources/{sid}/rotate-secret/"),
    ]
    assert [(r.status_code, r.json()["errors"][0]["code"]) for r in refused] == [(403, "api_key_not_allowed")] * 2
    assert await db_session.scalar(select(func.count()).select_from(MailSource)) == 1
    # Taking access away stays possible.
    off = await admin_client.patch(f"/api/v1/admin/mail-sources/{sid}/", json={"is_active": False})
    assert off.status_code == 200, off.text
    # Switching it on again reopens a way in.
    reopen = await admin_client.patch(f"/api/v1/admin/mail-sources/{sid}/", json={"is_active": True})
    assert (reopen.status_code, reopen.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")


async def test_a_key_may_send_is_active_true_for_a_source_that_is_already_on(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    minted = await http_source(db_session)
    resp = await admin_client.patch(
        f"/api/v1/admin/mail-sources/{minted.source.id}/", json={"name": "Renamed", "is_active": True}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Renamed"


async def test_a_person_cannot_use_the_admin_routes(auth_client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    calls = [
        await auth_client.get("/api/v1/admin/mail-sources/"),
        await auth_client.post("/api/v1/admin/mail-sources/", json={"name": "x"}),
        await auth_client.patch(f"/api/v1/admin/mail-sources/{minted.source.id}/", json={"is_active": False}),
        await auth_client.delete(f"/api/v1/admin/mail-sources/{minted.source.id}/"),
    ]
    assert {r.status_code for r in calls} == {403}


async def test_names_are_checked(admin_browser_client: AsyncClient) -> None:
    for name in ("", "   ", "n" * 101):
        resp = await admin_browser_client.post("/api/v1/admin/mail-sources/", json={"name": name})
        assert resp.status_code == 422, name
    resp = await admin_browser_client.post("/api/v1/admin/mail-sources/", json={"name": "x", "kind": "imap"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# The ingest command
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("mail_on")
async def test_ingest_stores_a_file_and_says_when_it_is_a_duplicate(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="specivo.cli.inbound_mail"):
        first = await cli.ingest(db_session, _mail(), source_ref=None, wait=False, wait_seconds=0)
        again = await cli.ingest(db_session, _mail(), source_ref=None, wait=False, wait_seconds=0)

    assert (first, again) == (cli.EXIT_OK, cli.EXIT_OK)
    [row] = await _messages(db_session)
    assert row.source_id is None
    assert f"Stored as message {row.id}" in caplog.text
    assert f"Duplicate of message {row.id}" in caplog.text


@pytest.mark.usefixtures("mail_on")
async def test_ingest_through_a_named_source(db_session: AsyncSession, caplog: pytest.LogCaptureFixture) -> None:
    minted = await http_source(db_session, "Edge MTA")
    await http_source(db_session, "Twin")
    await http_source(db_session, "Twin")

    assert await cli.ingest(db_session, _mail(1), source_ref="Edge MTA", wait=False, wait_seconds=0) == cli.EXIT_OK
    assert await cli.ingest(db_session, _mail(2), source_ref=str(minted.source.id), wait=False, wait_seconds=0) == 0
    with caplog.at_level(logging.ERROR, logger="specivo.cli.inbound_mail"):
        assert await cli.ingest(db_session, _mail(3), source_ref="Twin", wait=False, wait_seconds=0) == cli.EXIT_FAILED
        assert await cli.ingest(db_session, _mail(4), source_ref="Nobody", wait=False, wait_seconds=0) == 1
    assert "give the source id" in caplog.text
    assert {row.source_id for row in await _messages(db_session)} == {minted.source.id}


async def test_ingest_is_refused_while_incoming_mail_is_off(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="specivo.cli.inbound_mail"):
        status = await cli.ingest(db_session, _mail(), source_ref=None, wait=False, wait_seconds=0)
    assert status == cli.EXIT_FAILED
    assert "Refused: disabled" in caplog.text
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_ingest_wait_reports_the_outcome_or_times_out(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="specivo.cli.inbound_mail"):
        timed_out = await cli.ingest(db_session, _mail(), source_ref=None, wait=True, wait_seconds=0)
        [row] = await _messages(db_session)
        await run_pipeline(db_session, row.id)
        finished = await cli._wait(db_session, row.id, 0)

    assert (timed_out, finished) == (cli.EXIT_TIMEOUT, cli.EXIT_OK)
    assert "Still received" in caplog.text
    assert "Outcome: ignored (unmatched)" in caplog.text


def test_the_parser_reads_the_ingest_command() -> None:
    args = cli.build_parser().parse_args(["ingest", "message.eml", "--source", "Edge MTA", "--wait"])
    assert (args.command, args.file, args.source, args.wait, args.timeout) == (
        "ingest",
        "message.eml",
        "Edge MTA",
        True,
        60.0,
    )


# ---------------------------------------------------------------------------
# The credential and the clock while the body is read
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("mail_on")
async def test_a_secret_rotated_during_the_upload_is_refused(client: AsyncClient, db_session: AsyncSession) -> None:
    from specivo.services.inbound_mail.sources.admin import MailSourceService

    minted = await http_source(db_session)
    raw = _mail()

    async def body():
        yield raw[:100]
        # An administrator rotates the secret while the MTA is still sending.
        await MailSourceService().rotate_secret(db_session, minted.source, actor=None)
        await db_session.commit()
        yield raw[100:]

    resp = await client.post(
        f"/api/v1/mail/inbound/{minted.token}/",
        content=body(),
        headers={"Authorization": f"Bearer {minted.secret}", "Content-Type": "message/rfc822"},
    )

    assert resp.status_code == 401, resp.text
    assert await _messages(db_session) == []
    reasons = [r.details["reason"] for r in await _rejections(db_session)]
    assert reasons == ["secret_changed"]


@pytest.mark.usefixtures("mail_on")
async def test_deliver_refuses_when_the_secret_is_no_longer_the_one_checked(db_session: AsyncSession) -> None:
    from specivo.services.inbound_mail.sources.admin import MailSourceService
    from specivo.services.inbound_mail.sources.delivery import SourceCredentialChangedError

    minted = await http_source(db_session)
    checked = minted.source.secret
    await MailSourceService().rotate_secret(db_session, minted.source, actor=None)
    await db_session.commit()

    with pytest.raises(SourceCredentialChangedError):
        await deliver(db_session, _mail(), source_id=minted.source.id, expected_secret=checked)
    assert await _messages(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_a_body_that_takes_too_long_is_408(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setattr(get_settings(), "mail_in_http_read_seconds", 0.2)
    minted = await http_source(db_session)
    raw = _mail()

    async def slow():
        yield raw[:50]
        await asyncio.sleep(1)
        yield raw[50:]

    resp = await client.post(
        f"/api/v1/mail/inbound/{minted.token}/",
        content=slow(),
        headers={"Authorization": f"Bearer {minted.secret}", "Content-Type": "message/rfc822"},
    )

    assert resp.status_code == 408, resp.text
    assert resp.json()["errors"][0]["code"] == "request_timeout"
    assert await _messages(db_session) == []
