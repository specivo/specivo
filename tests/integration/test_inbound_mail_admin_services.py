"""Services behind the incoming mail administration: health alerts, tombstones, retention, storage shares.

- health (``specivo.services.inbound_mail.health``): a failing source alerts
  at the third failure and once until it recovers; a failed message alerts
  every active administrator and unread alerts merge; a burst of
  ``token_invalid`` rejections alerts at most once an hour; the dashboard
  summary; how an alert reads to an administrator and to a former one; and the
  hooks (IMAP poller, pipeline) that raise them;
- reply tombstones and the retention purge: a deleted reply row leaves its
  replay record across token lifetime changes; the purge is audited;
  removing a raw file clears the mail's fields too (``test_inbound_mail_purge_clears.py``);
- per-source storage share and "purge raw mail" of one source.
"""

from __future__ import annotations

import hashlib
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import mail_reply_token
from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMailAlert, InboundMessage, InboundReplyTombstone, MailSource
from specivo.models.notification import Notification
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import notification_render_inbound
from specivo.services.inbound_mail import health, storage, tombstones
from specivo.services.inbound_mail.handlers.reply import _already_handled
from specivo.services.inbound_mail.registry import Claim, Outcome
from specivo.services.inbound_mail.retention import purge_inbound_mail
from specivo.services.inbound_mail.settings import REPLY_ENABLED_KEY, REPLY_TOKEN_TTL_DAYS_KEY, TOKEN_TTL_MAX_DAYS
from specivo.services.inbound_mail.sources import admin as source_admin
from specivo.services.inbound_mail.sources import imap
from specivo.services.inbound_mail.sources.admin import MailSourceService
from specivo.services.inbound_mail.sources.delivery import (
    SourceShareFullError,
    StorageFullError,
    deliver,
    source_share_bytes,
)
from specivo.services.mail_reply_settings import ADDRESS_TEMPLATE
from specivo.services.settings_service import SettingsService
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.inbound_mail import build_message, enable_mail_in, ingest, registered_handlers, run_pipeline
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.fixtures.inbound_mail_http import http_source

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

_MB = 1024 * 1024
NOTIFICATIONS = "/api/v1/notifications/"
FAILED_TITLE = "An incoming message could not be processed"
DAY = timedelta(days=1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _audit(db: AsyncSession, event_type: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event_type).order_by(SecurityAuditLog.id)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _imap_source(db: AsyncSession, name: str = "Support mailbox", **fields: object) -> MailSource:
    values: dict[str, object] = {"is_active": True, "config": {}, "state": {}, **fields}
    source = MailSource(name=name, kind="imap", **values)  # type: ignore[arg-type]
    db.add(source)
    await db.commit()
    return source


async def _alert_keys(db: AsyncSession) -> list[str]:
    return list((await db.execute(select(InboundMailAlert.key).order_by(InboundMailAlert.key))).scalars().all())


async def _alerts_seen_by(client: AsyncClient) -> list[dict]:
    resp = await client.get(NOTIFICATIONS, params={"state": "all", "kind": "system"})
    assert resp.status_code == 200, resp.text
    return list(resp.json()["items"])


async def _stored_row(
    db: AsyncSession,
    *,
    raw: bytes | None = None,
    received_at=None,
    status: str = "processed",
    **values: object,
) -> InboundMessage:
    """A committed row; with *raw* the file is written and named by the row."""
    digest = hashlib.sha256(os.urandom(16)).hexdigest()
    path = None
    size = 0
    sha = digest
    if raw is not None:
        sha = hashlib.sha256(raw + os.urandom(4)).hexdigest()
        storage.write_raw(raw, sha)
        path, size = storage.file_name(sha), len(raw)
    row = InboundMessage(
        received_at=received_at or utcnow(),
        message_id_hash=digest,
        raw_sha256=sha,
        raw_size=size,
        raw_path=path,
        status=status,
        **{"processed_at": utcnow() if status in {"processed", "rejected", "ignored", "failed"} else None, **values},
    )
    db.add(row)
    await db.commit()
    return row


async def _user(db: AsyncSession, factory=UserFactory, **fields: object) -> User:
    user = factory.build(**fields)
    db.add(user)
    await db.flush()
    return user


# ---------------------------------------------------------------------------
# Health: a failing source
# ---------------------------------------------------------------------------


async def test_a_source_alerts_at_its_third_failure_in_a_row_and_only_once(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _imap_source(db_session)

    await health.source_failed(db_session, source.id, 1)
    await health.source_failed(db_session, source.id, 2)
    assert await _alerts_seen_by(admin_client) == []
    assert await _alert_keys(db_session) == []

    await health.source_failed(db_session, source.id, 3)
    await health.source_failed(db_session, source.id, 4)
    await health.source_failed(db_session, source.id, 9)

    [alert] = await _alerts_seen_by(admin_client)
    assert alert["event_count"] == 1
    assert alert["title"] == "Mail source Support mailbox failed 3 polls in a row"
    assert alert["subject"]["type"] == "admin"
    assert alert["subject"]["url"] == "/admin/incoming-mail/sources/"
    assert await _alert_keys(db_session) == [health.source_alert_key(source.id)]


async def test_a_new_failing_streak_after_recovery_alerts_again(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _imap_source(db_session)
    await health.source_failed(db_session, source.id, 3)

    await health.source_recovered(db_session, source.id)
    assert await _alert_keys(db_session) == []
    await health.source_failed(db_session, source.id, 3)

    assert await _alert_keys(db_session) == [health.source_alert_key(source.id)]
    assert sum(item["event_count"] for item in await _alerts_seen_by(admin_client)) == 2


async def test_another_source_failing_is_a_separate_incident(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    first = await _imap_source(db_session, "First mailbox")
    second = await _imap_source(db_session, "Second mailbox")

    await health.source_failed(db_session, first.id, 3)
    await health.source_failed(db_session, second.id, 3)

    titles = {item["title"] for item in await _alerts_seen_by(admin_client)}
    assert titles == {
        "Mail source First mailbox failed 3 polls in a row",
        "Mail source Second mailbox failed 3 polls in a row",
    }
    assert len(await _alert_keys(db_session)) == 2


async def test_the_imap_poller_alerts_on_the_third_failure_and_clears_the_incident_on_success(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    sid = (await _imap_source(db_session)).id

    for _ in range(2):
        await imap._record_failure(db_session, sid, "connection refused")
    assert await _alert_keys(db_session) == []
    await imap._record_failure(db_session, sid, "connection refused")
    await imap._record_failure(db_session, sid, "connection refused")

    assert len(await _alerts_seen_by(admin_client)) == 1
    stored = await db_session.get_one(MailSource, sid, populate_existing=True)
    assert stored.consecutive_failures == 4
    await imap._record_success(db_session, sid, None)
    stored = await db_session.get_one(MailSource, sid, populate_existing=True)
    assert (stored.consecutive_failures, await _alert_keys(db_session)) == (0, [])


async def test_deleting_a_failing_source_clears_its_incident(db_session: AsyncSession) -> None:
    source = await _imap_source(db_session)
    await health.source_failed(db_session, source.id, 3)
    assert await _alert_keys(db_session) == [health.source_alert_key(source.id)]

    await MailSourceService().delete(db_session, source, actor=None)
    await db_session.commit()

    assert await _alert_keys(db_session) == []


# ---------------------------------------------------------------------------
# Health: failed messages
# ---------------------------------------------------------------------------


async def test_a_failed_message_alerts_every_active_administrator_and_nobody_else(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    second_admin = await _user(db_session, AdminUserFactory)
    inactive_admin = await _user(db_session, AdminUserFactory, status="deactivated")
    service_admin = await _user(db_session, ServiceAccountFactory, is_admin=True)
    member = await _user(db_session)
    await db_session.commit()

    await health.message_failed(db_session, 1)

    ids = [admin_client.state.user.id, second_admin.id, inactive_admin.id, service_admin.id, member.id]  # type: ignore[attr-defined]
    notified = set((await db_session.scalars(select(Notification.user_id).where(Notification.user_id.in_(ids)))).all())
    assert notified == {admin_client.state.user.id, second_admin.id}  # type: ignore[attr-defined]


async def test_unread_failed_message_alerts_merge_and_a_read_one_starts_a_new_row(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await health.message_failed(db_session, 1)
    [single] = await _alerts_seen_by(admin_client)
    assert (single["title"], single["event_count"]) == (FAILED_TITLE, 1)
    assert single["subject"]["url"] == "/admin/incoming-mail/messages/?status=failed"

    await health.message_failed(db_session, 2)
    await health.message_failed(db_session, 3)
    [merged] = await _alerts_seen_by(admin_client)
    assert merged["event_count"] == 3
    assert "3" in merged["title"]

    read = await admin_client.post("/api/v1/notifications/bulk/", json={"action": "read", "ids": [merged["id"]]})
    assert read.status_code == 200, read.text
    await health.message_failed(db_session, 4)
    assert len(await _alerts_seen_by(admin_client)) == 2


# ---------------------------------------------------------------------------
# Health: reply address guessing
# ---------------------------------------------------------------------------


async def _token_invalid_rows(db: AsyncSession, count: int, at) -> None:
    db.add_all(
        InboundMessage(
            received_at=at,
            message_id_hash=hashlib.sha256(os.urandom(16)).hexdigest(),
            raw_sha256="0" * 64,
            raw_size=0,
            status="rejected",
            reason="token_invalid",
            processed_at=at,
        )
        for _ in range(count)
    )
    await db.commit()


async def test_a_burst_of_invalid_reply_addresses_alerts_above_fifty_in_ten_minutes(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    now = utcnow()
    await _token_invalid_rows(db_session, health.PROBE_THRESHOLD, now - timedelta(minutes=1))

    await health.token_rejected(db_session, now=now)
    assert await _alerts_seen_by(admin_client) == []

    await _token_invalid_rows(db_session, 1, now - timedelta(minutes=2))
    await health.token_rejected(db_session, now=now)

    [alert] = await _alerts_seen_by(admin_client)
    assert "guessing" in alert["title"]
    assert alert["subject"]["url"] == "/admin/incoming-mail/messages/?reason=token_invalid"


async def test_old_rejections_do_not_count_toward_a_burst(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    now = utcnow()
    await _token_invalid_rows(db_session, health.PROBE_THRESHOLD + 10, now - timedelta(minutes=11))

    await health.token_rejected(db_session, now=now)

    assert await _alerts_seen_by(admin_client) == []
    assert await _alert_keys(db_session) == []


async def test_the_guessing_alert_is_sent_at_most_once_an_hour(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    now = utcnow()
    await _token_invalid_rows(db_session, health.PROBE_THRESHOLD + 1, now - timedelta(minutes=1))
    await health.token_rejected(db_session, now=now)

    await health.token_rejected(db_session, now=now + timedelta(minutes=5))
    assert len(await _alerts_seen_by(admin_client)) == 1

    later = now + health.PROBE_EVERY + timedelta(minutes=1)
    await _token_invalid_rows(db_session, health.PROBE_THRESHOLD + 1, later - timedelta(minutes=1))
    await health.token_rejected(db_session, now=later)

    assert sum(item["event_count"] for item in await _alerts_seen_by(admin_client)) == 2


async def test_a_message_rejected_for_an_invalid_reply_address_reaches_the_probe_check(
    db_session: AsyncSession,
) -> None:
    await enable_mail_in(db_session)
    await SettingsService().set_many(
        db_session, {REPLY_ENABLED_KEY: "true", ADDRESS_TEMPLATE: "replies+{token}@example.org"}
    )
    await db_session.commit()
    # A well-formed token under a key that is not ours: it fails verification.
    forged = mail_reply_token.issue(1, 1, 1, 0, utcnow().date(), mail_reply_token.ReplyTokenKeys("x" * 48))
    accepted = await ingest(db_session, build_message(to=f"replies+{forged}@example.org"))

    with patch.object(health, "token_rejected", new=AsyncMock()) as spy:
        result = await run_pipeline(db_session, accepted.message_id)

    assert result is not None and (result.status, result.reason) == ("rejected", "token_invalid")
    spy.assert_awaited_once()


# ---------------------------------------------------------------------------
# Health: the pipeline's final failures
# ---------------------------------------------------------------------------


class FailingHandler:
    """Claims every message and raises, so each attempt fails technically."""

    key = "test_failing"
    priority = 50

    def claim(self, mail, message):
        return Claim({})

    async def process(self, session, mail, message, claim) -> Outcome:
        raise RuntimeError("the handler is broken")


async def test_a_message_that_fails_every_attempt_alerts_only_when_no_retry_is_left(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    moment = utcnow()

    with registered_handlers(FailingHandler()):
        for attempt in range(1, 5):
            await run_pipeline(db_session, accepted.message_id, now=moment + timedelta(hours=attempt))
            assert await _alerts_seen_by(admin_client) == [], f"alerted after attempt {attempt}"
        last = await run_pipeline(db_session, accepted.message_id, now=moment + timedelta(hours=5))

    assert last is not None and last.status == "failed"
    row = await db_session.get_one(InboundMessage, accepted.message_id, populate_existing=True)
    assert (row.attempts, row.next_attempt_at, row.reason) == (5, None, "max_attempts")
    [alert] = await _alerts_seen_by(admin_client)
    assert alert["title"] == FAILED_TITLE


async def test_a_message_whose_raw_file_is_missing_ends_failed_and_alerts(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await enable_mail_in(db_session)
    row = await _stored_row(db_session, status="received", processed_at=None)

    result = await run_pipeline(db_session, row.id)

    assert result is not None and (result.status, result.reason) == ("failed", "raw_missing")
    [alert] = await _alerts_seen_by(admin_client)
    assert alert["title"] == FAILED_TITLE


async def test_a_failure_to_send_an_alert_never_fails_the_work(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "_notify_admins", AsyncMock(side_effect=RuntimeError("no database for alerts")))

    await health.message_failed(db_session, 1)  # does not raise
    await health.source_failed(db_session, 5, 3)

    assert await _alert_keys(db_session) == []  # the incident was not taken: the next failure alerts again


# ---------------------------------------------------------------------------
# Health: the summary and how an alert reads
# ---------------------------------------------------------------------------


async def test_the_summary_counts_failing_sources_failed_and_stuck_messages(db_session: AsyncSession) -> None:
    now = utcnow()
    assert (await health.summary(db_session, now=now)).ok is True
    await _imap_source(db_session, "Failing", consecutive_failures=3)
    await _imap_source(db_session, "Recovering", consecutive_failures=2)
    await _imap_source(db_session, "Switched off", consecutive_failures=7, is_active=False)
    await _stored_row(db_session, status="failed", received_at=now - DAY, processed_at=now - DAY, reason="max_attempts")
    await _stored_row(
        db_session, status="failed", received_at=now - 8 * DAY, processed_at=now - 8 * DAY, reason="max_attempts"
    )
    # Received over a week ago, failed for good today: it counts.
    await _stored_row(
        db_session,
        status="failed",
        received_at=now - 8 * DAY,
        processed_at=now - timedelta(hours=1),
        reason="max_attempts",
    )
    await _stored_row(
        db_session, status="failed", received_at=now - DAY, reason="handler_error", next_attempt_at=now + DAY
    )
    await _stored_row(db_session, status="received", received_at=now - timedelta(minutes=20))
    await _stored_row(db_session, status="received", received_at=now - timedelta(hours=3))
    # A worker holds it (or the sweeper claims it again); the tile's link lists waiting rows only.
    await _stored_row(db_session, status="processing", received_at=now - timedelta(hours=2))
    await _stored_row(db_session, status="received", received_at=now - timedelta(minutes=5))
    await _stored_row(db_session, status="processed", received_at=now - timedelta(hours=5))

    found = await health.summary(db_session, now=now)

    assert (found.failing_sources, found.failed_messages, found.stuck_messages) == (1, 2, 2)
    assert found.ok is False


async def test_an_alert_reads_with_the_sources_current_name_or_a_generic_one_after_it_is_deleted(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _imap_source(db_session, "Old name")
    await health.source_failed(db_session, source.id, 3)
    source.name = "New name"
    await db_session.commit()

    [renamed] = await _alerts_seen_by(admin_client)
    assert renamed["title"] == "Mail source New name failed 3 polls in a row"

    await MailSourceService().delete(db_session, source, actor=None)
    await db_session.commit()
    [deleted] = await _alerts_seen_by(admin_client)
    assert deleted["title"] == "A mail source failed 3 polls in a row"


async def test_the_alert_names_the_failure_threshold_in_force(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notification_render_inbound, "SOURCE_FAILURES", 5)
    source = await _imap_source(db_session, "Support mailbox")
    await health.source_failed(db_session, source.id, 5)

    [alert] = await _alerts_seen_by(admin_client)

    assert alert["title"] == "Mail source Support mailbox failed 5 polls in a row"


async def test_a_reader_who_is_no_longer_an_administrator_sees_the_alert_as_inaccessible(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await health.message_failed(db_session, 1)
    [seen_as_admin] = await _alerts_seen_by(admin_client)
    assert seen_as_admin["accessible"] is True

    await db_session.execute(update(User).where(User.id == admin_client.state.user.id).values(is_admin=False))  # type: ignore[attr-defined]
    await db_session.commit()

    [seen_later] = await _alerts_seen_by(admin_client)
    assert seen_later["accessible"] is False
    assert seen_later["title"] == "An item you can no longer access"
    assert seen_later["subject"] is None
    assert "messages" not in str(seen_later)


# ---------------------------------------------------------------------------
# Tombstones and the retention purge
# ---------------------------------------------------------------------------


def _key(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


async def _reply_row(db: AsyncSession, sender: User, key: str, *, received_at, processed_at) -> InboundMessage:
    return await _stored_row(
        db,
        received_at=received_at,
        handler="reply",
        sender_user_id=sender.id,
        status="processed",
        details={"reply_dedupe_key": key},
        processed_at=processed_at,
    )


async def _set_ttl(db: AsyncSession, days: int) -> None:
    await SettingsService().set_many(db, {REPLY_TOKEN_TTL_DAYS_KEY: str(days)})
    await db.commit()


async def _tombstones(db: AsyncSession) -> list[InboundReplyTombstone]:
    return list((await db.scalars(select(InboundReplyTombstone).order_by(InboundReplyTombstone.id))).all())


async def test_a_reply_row_deleted_by_the_log_retention_leaves_a_tombstone_while_its_address_may_work(
    db_session: AsyncSession,
) -> None:
    now = utcnow()
    sender = await _user(db_session)
    old = now - (get_settings().mail_in_log_retention_days + 1) * DAY
    row = await _reply_row(db_session, sender, _key("kept"), received_at=old, processed_at=now - 10 * DAY)
    row_id, sender_id, processed_at = row.id, sender.id, row.processed_at  # the purge commits: objects expire

    result = await purge_inbound_mail(db_session, now=now)

    assert (result.rows, result.tombstones_kept) == (1, 1)
    assert await db_session.get(InboundMessage, row_id, populate_existing=True) is None
    [tombstone] = await _tombstones(db_session)
    assert (tombstone.handler, tombstone.sender_user_id, tombstone.dedupe_key) == ("reply", sender_id, _key("kept"))
    assert tombstone.processed_at == processed_at
    assert await tombstones.tombstoned(db_session, handler="reply", sender_user_id=sender_id, dedupe_key=_key("kept"))
    assert not await tombstones.tombstoned(
        db_session, handler="reply", sender_user_id=sender_id + 1, dedupe_key=_key("kept")
    )


async def test_a_row_older_than_the_maximum_finite_lifetime_still_leaves_a_tombstone(
    db_session: AsyncSession,
) -> None:
    now = utcnow()
    sender = await _user(db_session)
    old = now - (get_settings().mail_in_log_retention_days + 1) * DAY
    await _reply_row(
        db_session, sender, _key("old"), received_at=old, processed_at=now - (TOKEN_TTL_MAX_DAYS + 3) * DAY
    )

    result = await purge_inbound_mail(db_session, now=now)

    assert (result.rows, result.tombstones_kept) == (1, 1)
    assert [t.dedupe_key for t in await _tombstones(db_session)] == [_key("old")]


async def test_only_rows_that_hold_a_reply_dedupe_key_leave_tombstones(db_session: AsyncSession) -> None:
    now = utcnow()
    sender = await _user(db_session)
    old = now - (get_settings().mail_in_log_retention_days + 1) * DAY
    await _stored_row(db_session, received_at=old, handler="reply", sender_user_id=sender.id, details={})
    await _stored_row(db_session, received_at=old, handler="reply", details={"reply_dedupe_key": _key("nobody")})
    await _stored_row(db_session, received_at=old, details={"reply_dedupe_key": _key("no handler")})
    await _stored_row(
        db_session, received_at=old, handler="reply", sender_user_id=sender.id, details={"reply_dedupe_key": "short"}
    )

    result = await purge_inbound_mail(db_session, now=now)

    assert (result.rows, result.tombstones_kept) == (4, 0)


async def test_the_reply_handler_treats_a_tombstoned_dedupe_key_as_already_handled(db_session: AsyncSession) -> None:
    owner = await _user(db_session)
    other = await _user(db_session)
    message_id = "<reply-1@mail.example.com>"
    key = hashlib.sha256(f"7:{message_id}".encode()).hexdigest()
    reply = SimpleNamespace(payload=SimpleNamespace(issue_id=7), owner=owner, details={})

    assert await _already_handled(db_session, reply, message_id) is False  # type: ignore[arg-type]
    assert reply.details["reply_dedupe_key"] == key
    db_session.add(
        InboundReplyTombstone(handler="reply", sender_user_id=owner.id, dedupe_key=key, processed_at=utcnow())
    )
    await db_session.commit()

    assert await _already_handled(db_session, reply, message_id) is True  # type: ignore[arg-type]
    assert await _already_handled(db_session, reply, "<reply-2@mail.example.com>") is False  # type: ignore[arg-type]
    for_other = SimpleNamespace(payload=SimpleNamespace(issue_id=7), owner=other, details={})
    assert await _already_handled(db_session, for_other, message_id) is False  # type: ignore[arg-type]


async def test_existing_tombstones_survive_every_token_lifetime(
    db_session: AsyncSession,
) -> None:
    now = utcnow()
    sender_id = (await _user(db_session)).id
    db_session.add_all(
        InboundReplyTombstone(handler="reply", sender_user_id=sender_id, dedupe_key=_key(label), processed_at=at)
        for label, at in (("old", now - (TOKEN_TTL_MAX_DAYS + 3) * DAY), ("recent", now - 10 * DAY))
    )
    await db_session.commit()

    result = await purge_inbound_mail(db_session, now=now)

    assert result.tombstones_dropped == 0
    assert {t.dedupe_key for t in await _tombstones(db_session)} == {_key("old"), _key("recent")}

    db_session.add(
        InboundReplyTombstone(
            handler="reply", sender_user_id=sender_id, dedupe_key=_key("ancient"), processed_at=now - 900 * DAY
        )
    )
    await _set_ttl(db_session, 0)
    result = await purge_inbound_mail(db_session, now=now)

    assert result.tombstones_dropped == 0
    assert {t.dedupe_key for t in await _tombstones(db_session)} == {_key("old"), _key("recent"), _key("ancient")}


async def test_with_a_lifetime_of_zero_every_reply_row_leaves_a_tombstone(db_session: AsyncSession) -> None:
    now = utcnow()
    sender = await _user(db_session)
    await _set_ttl(db_session, 0)
    old = now - (get_settings().mail_in_log_retention_days + 5) * DAY
    await _reply_row(db_session, sender, _key("forever"), received_at=old, processed_at=old)

    result = await purge_inbound_mail(db_session, now=now)

    assert result.tombstones_kept == 1
    assert [t.dedupe_key for t in await _tombstones(db_session)] == [_key("forever")]


async def test_a_purge_that_removed_something_writes_one_audit_event_with_the_counts(
    db_session: AsyncSession,
) -> None:
    now = utcnow()
    sender = await _user(db_session)
    old = now - (get_settings().mail_in_log_retention_days + 1) * DAY
    await _reply_row(db_session, sender, _key("a"), received_at=old, processed_at=now - DAY)
    await _stored_row(db_session, received_at=old)
    db_session.add(
        InboundReplyTombstone(
            handler="reply", sender_user_id=sender.id, dedupe_key=_key("z"), processed_at=now - 200 * DAY
        )
    )
    await db_session.commit()

    result = await purge_inbound_mail(db_session, now=now)

    [event] = await _audit(db_session, "inbound_mail_purged")
    assert event.user_id is None
    assert event.details["rows"] == result.rows == 2
    assert event.details["tombstones_kept"] == result.tombstones_kept == 1
    assert event.details["tombstones_dropped"] == result.tombstones_dropped == 0
    assert event.details["raw_files"] == 0
    assert event.details["log_retention_days"] == get_settings().mail_in_log_retention_days


async def test_a_purge_that_removed_nothing_writes_no_audit_event(db_session: AsyncSession) -> None:
    await _stored_row(db_session)

    result = await purge_inbound_mail(db_session, now=utcnow())

    assert result.anything is False
    assert await _audit(db_session, "inbound_mail_purged") == []


# ---------------------------------------------------------------------------
# Storage share of a source
# ---------------------------------------------------------------------------


async def test_a_source_share_is_its_own_setting_or_an_equal_part_of_the_quota(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_storage_quota_mb", 100)
    first = (await http_source(db_session, "First")).source
    second = (await http_source(db_session, "Second")).source
    third = (await http_source(db_session, "Third")).source
    third.is_active = False
    await db_session.commit()

    assert await source_share_bytes(db_session, first) == 50 * _MB  # two active sources
    first.storage_share_mb = 30
    assert await source_share_bytes(db_session, first) == 30 * _MB
    assert await source_share_bytes(db_session, second) == 50 * _MB
    first.storage_share_mb = 0
    assert await source_share_bytes(db_session, first) == 0


async def test_a_delivery_over_the_sources_share_is_refused_as_temporary_and_stores_nothing(
    db_session: AsyncSession,
) -> None:
    await enable_mail_in(db_session)
    full = (await http_source(db_session, "Full")).source
    other = (await http_source(db_session, "Other")).source
    full.storage_share_mb = 0
    await db_session.commit()
    full_id, other_id = full.id, other.id

    with pytest.raises(SourceShareFullError) as refused:
        await deliver(db_session, build_message(message_id="<a@mail.example.com>"), source_id=full_id)
    await db_session.rollback()

    assert isinstance(refused.value, StorageFullError)
    assert (refused.value.temporary, refused.value.reason) == (True, "source_share_full")
    assert (await db_session.scalar(select(func.count()).select_from(InboundMessage))) == 0
    stored = await deliver(db_session, build_message(message_id="<b@mail.example.com>"), source_id=other_id)
    by_hand = await deliver(db_session, build_message(message_id="<c@mail.example.com>"), source_id=None)
    assert not stored.duplicate and not by_hand.duplicate


async def test_a_redelivery_and_an_over_size_message_are_not_refused_for_the_share(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await enable_mail_in(db_session)
    source = (await http_source(db_session)).source
    raw = build_message(message_id="<again@mail.example.com>")
    first = await deliver(db_session, raw, source_id=source.id)
    source.storage_share_mb = 0
    await db_session.commit()

    again = await deliver(db_session, raw, source_id=source.id)
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    big = await deliver(
        db_session, build_message(message_id="<big@mail.example.com>"), source_id=source.id, size=2 * _MB
    )

    assert again.duplicate and again.message_id == first.message_id
    assert big.too_large is True


async def test_a_sources_share_is_freed_when_its_finished_mail_is_purged(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await enable_mail_in(db_session)
    source = (await http_source(db_session)).source
    source.storage_share_mb = 1
    await db_session.commit()
    sid = source.id
    body = "y" * (600 * 1024)
    first = await deliver(db_session, build_message(message_id="<s1@mail.example.com>", body=body), source_id=sid)
    with pytest.raises(SourceShareFullError):
        await deliver(db_session, build_message(message_id="<s2@mail.example.com>", body=body), source_id=sid)
    await db_session.rollback()
    await db_session.execute(
        update(InboundMessage).where(InboundMessage.id == first.message_id).values(status="processed")
    )
    await db_session.commit()

    purged = await admin_client.post(f"/api/v1/admin/mail-sources/{sid}/purge-raw/")
    second = await deliver(db_session, build_message(message_id="<s2@mail.example.com>", body=body), source_id=sid)

    assert purged.json() == {"files": 1}
    assert second.duplicate is False


# ---------------------------------------------------------------------------
# Purging one source's raw mail
# ---------------------------------------------------------------------------


async def test_purging_a_sources_raw_mail_removes_only_finished_messages_and_keeps_the_log(
    admin_client: AsyncClient, db_session: AsyncSession, mail_in_storage
) -> None:
    mine = (await http_source(db_session, "Mine")).source
    other = (await http_source(db_session, "Other")).source
    now = utcnow()
    finished = {}
    for status in ("processed", "rejected", "ignored"):
        finished[status] = await _stored_row(
            db_session, raw=build_message(body=f"{status}\n"), status=status, source_id=mine.id, subject=f"s {status}"
        )
    finished["failed"] = await _stored_row(
        db_session, raw=build_message(body="failed\n"), status="failed", source_id=mine.id, subject="s failed"
    )
    waiting = {
        "received": await _stored_row(db_session, raw=build_message(body="r\n"), status="received", source_id=mine.id),
        "processing": await _stored_row(
            db_session, raw=build_message(body="p\n"), status="processing", source_id=mine.id
        ),
        "retry": await _stored_row(
            db_session,
            raw=build_message(body="t\n"),
            status="failed",
            source_id=mine.id,
            next_attempt_at=now + timedelta(minutes=5),
        ),
        "other source": await _stored_row(
            db_session, raw=build_message(body="o\n"), status="processed", source_id=other.id
        ),
    }
    paths = {key: mail_in_storage / row.raw_path for key, row in {**finished, **waiting}.items()}  # type: ignore[operator]

    resp = await admin_client.post(f"/api/v1/admin/mail-sources/{mine.id}/purge-raw/")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"files": 4}
    for key, row in finished.items():
        refreshed = await db_session.get_one(InboundMessage, row.id, populate_existing=True)
        assert refreshed.raw_path is None, key
        assert (refreshed.status, refreshed.subject) == (row.status, None)  # the row stays, its subject goes
        assert not paths[key].exists(), key
    for key, row in waiting.items():
        refreshed = await db_session.get_one(InboundMessage, row.id, populate_existing=True)
        assert refreshed.raw_path is not None, key
        assert paths[key].exists(), key
    [event] = await _audit(db_session, "mail_source_raw_purged")
    assert event.user_id == admin_client.state.user.id  # type: ignore[attr-defined]
    assert event.resource_id == mine.id
    assert event.details["files"] == 4
    assert event.details["source_id"] == mine.id
    assert (await db_session.scalar(select(func.count()).select_from(InboundMessage))) == 8


async def test_purging_the_raw_mail_of_an_unknown_source_is_404(admin_client: AsyncClient) -> None:
    resp = await admin_client.post("/api/v1/admin/mail-sources/999999999/purge-raw/")

    assert resp.status_code == 404, resp.text


async def test_purging_a_source_with_nothing_to_purge_is_audited_with_zero_files(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = (await http_source(db_session)).source

    resp = await admin_client.post(f"/api/v1/admin/mail-sources/{source.id}/purge-raw/")

    assert resp.json() == {"files": 0}
    [event] = await _audit(db_session, "mail_source_raw_purged")
    assert event.details["files"] == 0


async def test_purging_a_source_works_through_its_files_batch_by_batch_and_stops_at_its_time_budget(
    admin_client: AsyncClient, db_session: AsyncSession, mail_in_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (await http_source(db_session)).source
    sid = source.id
    rows = [
        await _stored_row(db_session, raw=build_message(body=f"batch {n}\n"), status="processed", source_id=sid)
        for n in range(5)
    ]
    ids = [row.id for row in rows]
    monkeypatch.setattr(source_admin, "PURGE_BATCH", 2)
    monkeypatch.setattr(source_admin, "PURGE_REQUEST_SECONDS", 0)

    out_of_time = await admin_client.post(f"/api/v1/admin/mail-sources/{sid}/purge-raw/")
    monkeypatch.setattr(source_admin, "PURGE_REQUEST_SECONDS", 60)
    batched = await admin_client.post(f"/api/v1/admin/mail-sources/{sid}/purge-raw/")

    assert out_of_time.json() == {"files": 0}
    assert batched.json() == {"files": 5}
    left = await db_session.scalar(
        select(func.count())
        .select_from(InboundMessage)
        .where(InboundMessage.id.in_(ids), InboundMessage.raw_path.is_not(None))
    )
    assert left == 0
