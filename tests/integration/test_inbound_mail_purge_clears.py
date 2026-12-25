"""Purging a raw file clears what its log row holds from the mail, on both paths.

The retention purge and an administrator's purge of one source go through
``retention.raw_purged_values``: the subject, the sender's and recipients'
addresses and names, and attachment file names in ``details`` go with the
file. The row keeps its timestamps, source, status, reason, size, hashes and
the linked user, issue and comment.
"""

from __future__ import annotations

import hashlib
import os
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage
from specivo.models.user import User
from specivo.services.inbound_mail import storage
from specivo.services.inbound_mail.retention import purge_inbound_mail
from specivo.testing.inbound_mail import build_message
from tests.factories.user import UserFactory
from tests.fixtures.inbound_mail_http import http_source

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

_DETAILS = {
    "skipped_attachments": [{"reason": "too_large", "filename": "salaries-2026.xlsx"}, {"reason": "type"}],
    "skipped_filenames": ["salaries-2026.xlsx"],
    "classified_by": "normal",
    "notice": {"to_user_id": 1, "template": "skipped_attachments"},
}


async def _mail_row(db: AsyncSession, sender: User, *, source_id: int | None, received_days_ago: int) -> InboundMessage:
    raw = build_message(body=f"Figures attached. {os.urandom(4).hex()}\n")
    sha = hashlib.sha256(raw).hexdigest()
    storage.write_raw(raw, sha)
    received = utcnow() - timedelta(days=received_days_ago)
    row = InboundMessage(
        received_at=received,
        message_id_hash=hashlib.sha256(os.urandom(16)).hexdigest(),
        message_id="figures-1@mail.example.com",
        raw_sha256=sha,
        raw_size=len(raw),
        raw_path=storage.file_name(sha),
        source_id=source_id,
        subject="Salaries for the northern team",
        from_name="Alex Doe",
        from_address="alex@example.com",
        envelope_from="alex@example.com",
        envelope_to=["replies+abc@example.org", "tracker@example.com"],
        status="rejected",
        reason="auth_failed",
        classification="normal",
        sender_user_id=sender.id,
        details=dict(_DETAILS),
        auth_results=dict(_AUTH),
        processed_at=received,
    )
    db.add(row)
    await db.commit()
    return row


_AUTH = {
    "trusted": True,
    "authserv_id": "mx.example.org",
    "dmarc": "fail",
    "dkim": [["pass", "mailer.example.net"], ["fail", "example.com"]],
    "spf": ["softfail", "bounce.example.net"],
    "aligned_pass": False,
}


def _assert_cleared(row: InboundMessage, before: dict[str, object]) -> None:
    assert row.raw_path is None
    assert row.message_id is None
    assert row.auth_results == {
        "trusted": True,
        "dmarc": "fail",
        "dkim": ["pass", "fail"],
        "spf": "softfail",
        "aligned_pass": False,
    }
    assert (row.subject, row.from_name, row.from_address, row.envelope_from) == (None, None, None, None)
    assert row.envelope_to == []
    assert "salaries" not in str(row.details).lower()
    assert row.details["skipped_attachments"] == [{"reason": "too_large"}, {"reason": "type"}]
    assert row.details["classified_by"] == "normal"
    assert row.details["notice"] == _DETAILS["notice"]
    kept = {key: getattr(row, key) for key in before}
    assert kept == before


def _kept(row: InboundMessage) -> dict[str, object]:
    keys = ("received_at", "processed_at", "source_id", "status", "reason", "classification", "raw_size")
    return {key: getattr(row, key) for key in (*keys, "raw_sha256", "message_id_hash", "sender_user_id")}


async def test_the_retention_purge_clears_the_mail_fields_with_the_raw_file(db_session: AsyncSession) -> None:
    sender = UserFactory.build()
    db_session.add(sender)
    await db_session.flush()
    row = await _mail_row(
        db_session, sender, source_id=None, received_days_ago=get_settings().mail_in_raw_retention_days + 1
    )
    before, row_id = _kept(row), row.id

    result = await purge_inbound_mail(db_session, now=utcnow())

    assert result.raw_files >= 1
    _assert_cleared(await db_session.get_one(InboundMessage, row_id, populate_existing=True), before)


async def test_purging_one_sources_raw_mail_clears_the_mail_fields(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    sender = UserFactory.build()
    db_session.add(sender)
    await db_session.flush()
    source = (await http_source(db_session)).source
    row = await _mail_row(db_session, sender, source_id=source.id, received_days_ago=1)
    before, row_id, sid = _kept(row), row.id, source.id

    resp = await admin_client.post(f"/api/v1/admin/mail-sources/{sid}/purge-raw/")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"files": 1}
    _assert_cleared(await db_session.get_one(InboundMessage, row_id, populate_existing=True), before)


async def test_a_row_logged_from_its_headers_only_is_cleared_after_the_raw_retention(db_session: AsyncSession) -> None:
    sender = UserFactory.build()
    db_session.add(sender)
    await db_session.flush()
    days = get_settings().mail_in_raw_retention_days
    old = await _mail_row(db_session, sender, source_id=None, received_days_ago=days + 1)
    young = await _mail_row(db_session, sender, source_id=None, received_days_ago=1)
    old_id, young_id = old.id, young.id
    for row in (old, young):
        storage.delete_raw(str(row.raw_path))
    # Over the size cap: never had a file.
    await db_session.execute(
        update(InboundMessage)
        .where(InboundMessage.id.in_([old_id, young_id]))
        .values(raw_path=None, reason="too_large")
        .execution_options(synchronize_session=False)
    )
    await db_session.commit()
    before = _kept(await db_session.get_one(InboundMessage, old_id, populate_existing=True))

    result = await purge_inbound_mail(db_session, now=utcnow())

    assert result.rows_cleared == 1
    _assert_cleared(await db_session.get_one(InboundMessage, old_id, populate_existing=True), before)
    kept = await db_session.get_one(InboundMessage, young_id, populate_existing=True)
    assert (kept.subject, kept.from_address, kept.message_id) == (
        "Salaries for the northern team",
        "alex@example.com",
        "figures-1@mail.example.com",
    )
