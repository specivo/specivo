"""Conversation retention as core sees it: the project's setting, the daily run with its audit row, the preview.

How long conversations are kept and what a run deletes is the conversations
package's (``conversations.api.retention``). Here:

- **The project's setting** ``conversation_retention_days`` (``projects.settings``):
  its chats keep their messages for that many days, never longer than the
  instance does. Audited, since the next run deletes by it
  (``project_conversation_retention_changed``).
- :func:`run_and_audit`: the daily run (``apply_conversation_retention``). One
  audit row ``conversation_retention_applied`` for each run that deleted
  something or could not, autonomous: months, ids and counts, never text. It
  is written also when the run was stopped part way.
- :func:`preview`: for administrators, the settings, when the next run is and
  what it would delete if nothing changed until then.
- :func:`holds`: the conversations on legal hold, for administrators.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.constants import CONVERSATION_RETENTION_AT
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.core.task_limits import soft_limit_reached
from specivo.models.project import Project
from specivo.schemas.conversation_retention import (
    ExpiringConversation,
    ExpiringMonth,
    RetentionPreview,
    RetentionSettings,
)
from specivo.services.audit_principal import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.schemas.project import ProjectUpdate

SETTING = "conversation_retention_days"
#: Conversations and months listed in one audit row or preview; the counts cover all of them.
LISTED = 500

_audit = SecurityAuditService()


# ---------------------------------------------------------------------------
# The project's setting
# ---------------------------------------------------------------------------


def retention_days(settings: Mapping[str, Any] | None) -> int | None:
    """The project's own days; None when it follows the instance (also for an unusable value)."""
    value = (settings or {}).get(SETTING)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def settings_change(data: ProjectUpdate) -> dict[str, Any]:
    """What an update stores; 422 for more days than the instance keeps. An explicit null follows the instance."""
    if SETTING not in data.model_fields_set:
        return {}
    if data.conversation_retention_days is not None:
        conversations.retention.require_shorter(data.conversation_retention_days)
    return {SETTING: data.conversation_retention_days}


async def refuse_shortening(session: AsyncSession, project: Project, changes: Mapping[str, Any], actor: User) -> None:
    """403 for fewer days than now unless *actor*, and an agent's person, may delete conversations.

    Fewer days delete messages for good, also in chats the actor may not open. More days, or none, are free.
    """
    new, old = changes.get(SETTING), retention_days(project.settings)
    if new is None or (old is not None and new >= old):
        return
    if not await conversations.may_write(session, actor, project.id, conversations.PERMISSION_DELETE):
        raise PermissionDeniedError(_("Only who may delete conversations may keep their messages for a shorter time"))


async def audit_setting(
    session: AsyncSession, project: Project, old: int | None, actor: User | None, request: Any = None
) -> None:
    new = retention_days(project.settings)
    if new == old:
        return
    await _audit.log_event(
        session,
        AuditEvent.PROJECT_CONVERSATION_RETENTION_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={"project_key": project.key, "old": old, "new": new, **(principal_details(actor) if actor else {})},
        request=request,
    )


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


async def run_and_audit(session: AsyncSession, at: datetime | None = None) -> conversations.RetentionResult:
    """Delete what is past its retention; commits step by step, and the audit row last."""
    result = conversations.RetentionResult()
    try:
        await conversations.apply_retention(session, at or datetime.now(UTC), result, soft_limit_reached)
    except BaseException as exc:
        result.stopped = True
        result.failures.append(conversations.RetentionFailure("run", type(exc).__name__))
        raise
    finally:
        await session.rollback()  # nothing is open unless the run was stopped part way
        if result.did_anything:
            await _audit.log_event(session, AuditEvent.CONVERSATION_RETENTION_APPLIED, details=_details(result))
            await session.commit()
    return result


def _month(month: conversations.MonthPlan) -> dict[str, Any]:
    return {"kind": month.kind, "month": f"{month.month:%Y-%m}"}


def _details(result: conversations.RetentionResult) -> dict[str, Any]:
    return {
        "months_dropped": [{**_month(month), "messages": month.messages} for month in result.dropped[:LISTED]],
        "partitions_dropped": result.partitions,
        "months_held": [_month(month) for month in result.held[:LISTED]],
        "months_blocked": [_month(month) for month in result.blocked[:LISTED]],
        "conversation_ids": sorted(result.messages)[:LISTED],
        "conversations": len(result.messages),
        "messages_deleted": sum(result.messages.values()),
        "requests_deleted": result.requests,
        "message_keys_deleted": result.message_keys,
        "ingest_batches_deleted": result.ingest_batches,
        "failures": [{"target": f.target, "error": f.error} for f in result.failures[:LISTED]],
        "stopped_early": result.stopped,
        "autonomous": True,
    }


# ---------------------------------------------------------------------------
# The preview
# ---------------------------------------------------------------------------


def next_run(now: datetime) -> datetime:
    today = datetime.combine(now.astimezone(UTC).date(), CONVERSATION_RETENTION_AT, tzinfo=UTC)
    return today if today > now else today + timedelta(days=1)


async def preview(session: AsyncSession, now: datetime | None = None) -> RetentionPreview:
    """What the next run deletes, by the plan the run itself makes. The caller has checked for an administrator."""
    at = next_run(now or datetime.now(UTC))
    plan = await conversations.retention.make_plan(session, at)
    months = conversations.retention.instance_months()
    chosen = [plan.conversations[cid] for cid in sorted(plan.conversations)]
    listed = {c.project_id for c in chosen[:LISTED]}
    named = await session.execute(select(Project.id, Project.key).where(id_in(Project.id, listed)))
    keys = dict(named.tuples().all())
    return RetentionPreview(
        settings=RetentionSettings(
            chat_months=months[conversations.KIND_CHAT],
            email_months=months[conversations.KIND_EMAIL],
            meeting_months=months[conversations.KIND_MEETING],
        ),
        next_run_at=at,
        months=[
            ExpiringMonth(kind=m.kind, month=f"{m.month:%Y-%m}", action=m.action, messages=m.messages)
            for m in plan.months
        ],
        conversations=[
            ExpiringConversation(
                kind=c.kind,
                project_key=keys.get(c.project_id),
                number=c.number,
                messages=c.messages,
            )
            for c in chosen[:LISTED]
        ],
        conversation_count=len(chosen),
        message_count=plan.messages,
        request_count=plan.requests,
    )


# ---------------------------------------------------------------------------
# Legal holds
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HeldConversation:
    """A conversation on hold in a project whose holds the reader may set."""

    project_key: str
    kind: str
    number: int


@dataclass(frozen=True, slots=True)
class Holds:
    """The holds in force: *named* are the first of them the reader may know, *total* counts all."""

    named: list[HeldConversation]
    total: int


async def holds(session: AsyncSession, admin: User) -> Holds:
    """The conversations on legal hold, for an administrator: named only where *admin* may manage the project."""
    held = await conversations.conversations_on_hold(session)
    ids = {chat.project_id for chat in held}
    rows = await session.execute(select(Project.id, Project.key).where(id_in(Project.id, ids)))
    keys = {
        pid: key
        for pid, key in rows.tuples()
        if await conversations.may_write(session, admin, pid, conversations.PERMISSION_LEGAL_HOLD)
    }
    named = [HeldConversation(keys[c.project_id], c.kind, c.number) for c in held if c.project_id in keys]
    named.sort(key=lambda c: (c.project_key, c.kind, c.number))
    return Holds(named[:LISTED], len(held))
