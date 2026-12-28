"""The reminders of client requests: the sweep, and what new settings do to requests that wait.

The sweep (``tasks.conversations.sweep_request_gaps``, every five minutes)
takes one chat per transaction: the requests go up a level and the people
get their notifications together, or neither happens. A chat that fails is
logged and does not hold up the others; it is tried again by the next run.
No person does this: each chat's reminders are audited without an actor, as
``autonomous``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.error_text import describe_error
from specivo.core.utils import utcnow
from specivo.models.project import Project
from specivo.services import chat_request_notifications
from specivo.services.conversation_request_settings import instance_timezone, request_rules, working_hours
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

_audit = SecurityAuditService()


async def sweep(session: AsyncSession, now: datetime | None = None) -> int:
    """Give every reminder that is due; how many requests went up a level. Commits after each chat."""
    now = now or utcnow()
    due = await conversations.chat_reminders.chats_due(session, now)
    await session.commit()
    reminded = 0
    for conversation_id in due:
        try:
            reminded += await _remind(session, conversation_id, now)
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - one chat must not hold up the others
            await session.rollback()
            logger.error("Could not remind of the requests of chat %s: %s", conversation_id, describe_error(exc))
        # Nothing read for one chat is used for the next: roles and members change meanwhile.
        session.expunge_all()
        clear_role_cache(session)
    return reminded


async def _remind(session: AsyncSession, conversation_id: int, now: datetime) -> int:
    reminders = await conversations.chat_reminders.take(session, conversation_id, now)
    if reminders is None:
        return 0
    told = await chat_request_notifications.write(session, reminders)
    if told is None:
        await session.rollback()
        return 0
    await _audit.log_event(
        session,
        event_type=AuditEvent.CONVERSATION_REQUEST_REMINDED,
        resource_type="conversation",
        resource_id=conversation_id,
        project_id=reminders.project_id,
        details={"autonomous": True, "requests": reminders.levels, "notified": told},
    )
    return len(reminders.levels)


async def after_settings_change(session: AsyncSession, project: Project, before: Mapping[str, Any] | None) -> None:
    """The project's settings were *before*: when that changes a due time, the requests that wait follow."""
    timezone = await instance_timezone(session)
    old, new = request_rules(before, timezone), request_rules(project.settings, timezone)
    if (old.gap, old.issue_gap, old.requires_issue, old.calendar) == (
        new.gap,
        new.issue_gap,
        new.requires_issue,
        new.calendar,
    ):
        return
    await conversations.chat_reminders.apply_rules(session, project.id, utcnow())


async def after_timezone_change(session: AsyncSession) -> None:
    """The instance has another time zone: so do the working hours of the projects without their own."""
    waiting = await conversations.chat_reminders.projects_with_requests(session)
    rows = await session.execute(
        select(Project.id, Project.settings).where(Project.id.in_(waiting)).order_by(Project.id)
    )
    now = utcnow()
    for project_id, settings in rows.tuples().all():
        if working_hours(settings).timezone is None:
            await conversations.chat_reminders.apply_rules(session, project_id, now)
