"""Incoming mail health: in-app alerts to administrators, each incident notified once.

Three incidents, each an in-app ``system`` notification to every active
administrator (ids only; the sentence is rendered when read,
``notification_render_inbound``):

- a source failed :data:`SOURCE_FAILURES` polls in a row: once, until it
  succeeds again (the ``inbound_mail_alerts`` row ``source_failing:<id>`` is
  written with the alert and removed on recovery);
- a message ended as ``failed`` (no retry left): unread alerts merge into one
  row that counts them;
- more than :data:`PROBE_THRESHOLD` ``token_invalid`` rejections within
  :data:`PROBE_WINDOW` (someone may be guessing reply addresses): at most once
  per :data:`PROBE_EVERY`.

Taking the alert row is one atomic statement, so workers that see the same
incident at once send it once. An alert never fails the work that found the
incident: a failure to send it is logged and the work goes on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMailAlert, InboundMessage, InboundReason, InboundStatus, MailSource
from specivo.models.notification import NotificationKind, NotificationReason
from specivo.models.user import User

logger = logging.getLogger(__name__)

#: Polls in a row that make a failing source an incident.
SOURCE_FAILURES = 3
#: ``token_invalid`` rejections within :data:`PROBE_WINDOW` that make an incident.
PROBE_THRESHOLD = 50
PROBE_WINDOW = timedelta(minutes=10)
PROBE_EVERY = timedelta(hours=1)
PROBE_KEY = "token_probe"

#: ``data["subject"]["type"]`` of each alert (``id`` is the source, or 0).
SOURCE_SUBJECT = "mail_source"
FAILED_SUBJECT = "inbound_failed"
PROBE_SUBJECT = "inbound_probe"
SUBJECT_TYPES: frozenset[str] = frozenset({SOURCE_SUBJECT, FAILED_SUBJECT, PROBE_SUBJECT})


def source_alert_key(source_id: int) -> str:
    """The ``inbound_mail_alerts`` key of source *source_id* failing."""
    return f"source_failing:{int(source_id)}"


async def _admin_ids(session: AsyncSession) -> list[int]:
    from specivo.services.anonymous_user_service import real_users_clause

    stmt = select(User.id).where(
        User.is_admin.is_(True), User.status == "active", User.is_service_account.is_(False), real_users_clause()
    )
    return list((await session.execute(stmt.order_by(User.id))).scalars().all())


async def _notify_admins(session: AsyncSession, subject: tuple[str, int], at: datetime) -> None:
    from specivo.models.notification import NotificationCategory
    from specivo.services.notification_preferences import resolve_channels
    from specivo.services.notification_writer import RowSpec, store

    category = NotificationCategory.SYSTEM.value
    admins = await _admin_ids(session)
    channels = await resolve_channels(session, None, {(uid, category) for uid in admins})  # type: ignore[arg-type]
    rows = [
        RowSpec(
            user_id=user_id,
            kind=NotificationKind.SYSTEM,
            reason=NotificationReason.ADMINISTRATOR,
            project_id=None,  # type: ignore[arg-type]  # a system row may have no project
            issue_id=None,
            journal_id=None,
            actor_id=None,
            at=at,
            subject=subject,
        )
        for user_id in admins
        if channels[(user_id, category)][0]  # in-app system notifications on
    ]
    await store(session, rows)


async def _take_once(session: AsyncSession, key: str, now: datetime, every: timedelta | None) -> bool:
    """Take alert *key*: True when this caller sends it (never sent, or last sent more than *every* ago)."""
    stmt = pg_insert(InboundMailAlert).values(key=key, sent_at=now)
    if every is None:
        stmt = stmt.on_conflict_do_nothing(index_elements=["key"])
    else:
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"sent_at": now},
            where=InboundMailAlert.sent_at <= now - every,
        )
    return (await session.execute(stmt.returning(InboundMailAlert.key))).scalar_one_or_none() is not None


async def _guarded(session: AsyncSession, what: str, work) -> None:
    """Run *work* and commit; any failure is logged and rolled back, never raised."""
    try:
        await work()
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Incoming mail: the %s alert could not be sent", what)


async def source_failed(session: AsyncSession, source_id: int, failures: int) -> None:
    """Source *source_id* failed its poll for the *failures*-th time in a row. Commits."""
    if failures < SOURCE_FAILURES:
        return

    async def work() -> None:
        now = utcnow()
        if await _take_once(session, source_alert_key(source_id), now, None):
            await _notify_admins(session, (SOURCE_SUBJECT, source_id), now)

    await _guarded(session, "failing source", work)


async def source_recovered(session: AsyncSession, source_id: int) -> None:
    """Source *source_id* polled well: its next failing streak is a new incident. Commits."""

    async def work() -> None:
        await session.execute(delete(InboundMailAlert).where(InboundMailAlert.key == source_alert_key(source_id)))

    await _guarded(session, "recovered source", work)


async def message_failed(session: AsyncSession, message_id: int) -> None:
    """Message *message_id* ended as ``failed`` with no retry left. Commits."""

    async def work() -> None:
        await _notify_admins(session, (FAILED_SUBJECT, 0), utcnow())

    logger.info("Inbound message %d failed for good; administrators are told", message_id)
    await _guarded(session, "failed message", work)


async def token_rejected(session: AsyncSession, *, now: datetime | None = None) -> None:
    """A message was rejected as ``token_invalid``: alert on a burst, at most once per :data:`PROBE_EVERY`. Commits."""

    async def work() -> None:
        at = now or utcnow()
        count = await session.scalar(
            select(func.count())
            .select_from(InboundMessage)
            .where(
                InboundMessage.reason == InboundReason.TOKEN_INVALID.value,
                InboundMessage.received_at > at - PROBE_WINDOW,
            )
        )
        if int(count or 0) > PROBE_THRESHOLD and await _take_once(session, PROBE_KEY, at, PROBE_EVERY):
            await _notify_admins(session, (PROBE_SUBJECT, 0), at)

    await _guarded(session, "token probe", work)


#: A ``received`` message older than this is stuck (the pipeline should have taken it within seconds).
STUCK_AFTER = timedelta(minutes=15)
#: How far back the dashboard counts failed messages.
FAILED_WINDOW = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class HealthSummary:
    """What the admin dashboard tile shows: nothing to show when every count is 0."""

    failing_sources: int
    failed_messages: int
    stuck_messages: int

    @property
    def ok(self) -> bool:
        return not (self.failing_sources or self.failed_messages or self.stuck_messages)


async def summary(session: AsyncSession, *, now: datetime | None = None) -> HealthSummary:
    """Failing active sources, messages that failed for good in the last week, and messages left waiting."""
    at = now or utcnow()
    failing = await session.scalar(
        select(func.count())
        .select_from(MailSource)
        .where(MailSource.is_active.is_(True), MailSource.consecutive_failures >= SOURCE_FAILURES)
    )
    failed = await session.scalar(
        select(func.count())
        .select_from(InboundMessage)
        .where(
            InboundMessage.status == InboundStatus.FAILED.value,
            InboundMessage.next_attempt_at.is_(None),
            # When it failed for good, not when it came in: an old message can fail today.
            func.coalesce(InboundMessage.processed_at, InboundMessage.received_at) > at - FAILED_WINDOW,
        )
    )
    stuck = await session.scalar(
        select(func.count())
        .select_from(InboundMessage)
        .where(
            # Waiting rows only, as the tile's link filters them; a row a dead worker left
            # in ``processing`` is claimed again by the sweeper.
            InboundMessage.status == InboundStatus.RECEIVED.value,
            InboundMessage.received_at < at - STUCK_AFTER,
        )
    )
    return HealthSummary(int(failing or 0), int(failed or 0), int(stuck or 0))
