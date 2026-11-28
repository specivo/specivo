"""Agent activity ingest v1: the batch upsert behind ``POST /api/v1/agent-activity/ingest``.

The contract (``docs/contracts/agent-activity/v1/README.md``) is the
reference. Each record runs in a savepoint of its own: a rejected record
leaves nothing behind and never affects the others.

Anchor
------
A record names a usage entry by ``usage_key``: the ``idempotency_key`` of an
entry of the record's target user. That entry is the activity's anchor; the
activity has no project or issue of its own and is read through it. The
anchor must exist (``usage_not_found``: the reporter sends the record again on
its next push), must have been reported by the same account (``key_conflict``
for one's own usage) and must be of the record's tool, session and day
(``invalid_record`` on ``usage_key``).

Authorization
-------------
The account needs what it would need to report the anchor entry's usage now:
``require_can_log`` in the anchor's project (``log_ai_usage``, or
``log_ai_usage_for_others`` with ``on_behalf_of``; unassigned usage for
someone else is for administrators). Against login enumeration, an
``on_behalf_of`` record gets the one ``forbidden`` of the usage ingest when
the account may not log for others anywhere or is refused in the anchor's
project, and ``usage_not_found`` both for a login that does not exist and for
a person without such an entry reported by this account, so the answers never
tell logins apart.

Replays
-------
A record is the complete summary of its group, keyed by ``(target user,
idempotency_key)``: a resend replaces everything stored (``updated``, the
revision grows) or changes nothing (``unchanged``). A record of a lower level
than the stored one clears what only the higher level carried.

Audit
-----
Like the usage ingest: an activity stored or changed for someone else writes
``agent_activity_reported_for_other``, without the summary's content.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.agent_activity_ingest import ActivityRecord, check_level, parse_record, record_validator
from specivo.core.exceptions import AppError
from specivo.core.ingest_contract import (
    Problem,
    RecordRejectedError,
    check_schema,
    strip_unknown,
    unknown_fields_warning,
)
from specivo.core.utils import utcnow
from specivo.models.agent_work_activity import COUNTER_COLUMNS, AgentWorkActivity
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.agent_work_session_rebuilds import queue_rebuild
from specivo.services.ai_usage_ingest_service import contract_error
from specivo.services.ai_usage_service import ON_BEHALF_REFUSED, AiUsageService
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

logger = logging.getLogger(__name__)

_usage = AiUsageService()
_audit = SecurityAuditService()


def _refused() -> RecordRejectedError:
    """The one rejection of an ``on_behalf_of`` record the sender may not tell apart from any other."""
    return RecordRejectedError("forbidden", ON_BEHALF_REFUSED, "on_behalf_of")


def _usage_not_found() -> RecordRejectedError:
    return RecordRejectedError(
        "usage_not_found",
        "No usage entry with this key reported by this account; send the usage record first",
        "usage_key",
    )


@dataclass
class ActivityResult:
    index: int
    idempotency_key: str | None
    status: str = "rejected"
    activity_id: int | None = None
    revision: int | None = None
    usage_entry_id: int | None = None
    warnings: list[Problem] = field(default_factory=list)
    error: Problem | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "activity_id": self.activity_id,
            "revision": self.revision,
            "usage_entry_id": self.usage_entry_id,
            "warnings": [w.as_dict() for w in self.warnings],
            "error": self.error.as_dict() if self.error is not None else None,
        }


@dataclass
class _Batch:
    actor: User
    api_key_id: int | None
    request: Request | None
    now: datetime
    users: dict[str, User | None] = field(default_factory=dict)
    seen: set[tuple[str, str]] = field(default_factory=set)
    for_others_anywhere: bool | None = None


class AgentActivityIngestService:
    """Validates, anchors and upserts a batch of agent activity records."""

    async def ingest(
        self,
        session: AsyncSession,
        actor: User,
        records: list[Any],
        *,
        api_key_id: int | None = None,
        request: Request | None = None,
    ) -> list[ActivityResult]:
        """One :class:`ActivityResult` per record, in order. Never raises for a bad record."""
        batch = _Batch(actor=actor, api_key_id=api_key_id, request=request, now=utcnow())
        return [await self._one(session, batch, index, raw) for index, raw in enumerate(records)]

    # -- one record ----------------------------------------------------------------

    async def _one(self, session: AsyncSession, batch: _Batch, index: int, raw: Any) -> ActivityResult:
        key = raw.get("idempotency_key") if isinstance(raw, dict) else None
        result = ActivityResult(index=index, idempotency_key=key if isinstance(key, str) else None)
        unknown, problem = check_schema(record_validator(), raw)
        if unknown:
            result.warnings.append(unknown_fields_warning(unknown))
        # A property above the record's level is named before any other error.
        problem = check_level(raw) or problem
        if problem is not None:
            result.error = problem
            return result
        try:
            record = parse_record(strip_unknown(raw, unknown), batch.now)
        except RecordRejectedError as exc:
            result.error = exc.problem
            return result
        except KeyError, IndexError, TypeError, ValueError:
            # A shape the schema let through but the parser does not expect: refuse the record, not the batch.
            logger.warning("Agent activity ingest: record %d could not be parsed", index, exc_info=True)
            result.error = Problem("invalid_record", "The record could not be read")
            return result

        savepoint = await session.begin_nested()
        try:
            await self._write(session, batch, record, result)
        except RecordRejectedError as exc:
            await savepoint.rollback()
            result.error = exc.problem
        except AppError as exc:
            await savepoint.rollback()
            result.error = contract_error(exc)
        except IntegrityError, DBAPIError:
            await savepoint.rollback()
            logger.exception("Agent activity ingest: record %d failed in the database", index)
            result.error = Problem("internal_error", "The record could not be stored; send it again later")
        else:
            if savepoint.is_active:
                await savepoint.commit()
            return result
        result.status = "rejected"
        result.activity_id = result.revision = result.usage_entry_id = None
        return result

    async def _write(
        self, session: AsyncSession, batch: _Batch, record: ActivityRecord, result: ActivityResult
    ) -> None:
        actor = batch.actor
        login = record.on_behalf_of
        if login is not None and login.lower() == actor.login.lower():
            login = None
        seen = (login.lower() if login is not None else "", record.idempotency_key)
        if seen in batch.seen:
            raise RecordRejectedError(
                "duplicate_key", "The batch already holds a record with this idempotency key", "idempotency_key"
            )
        batch.seen.add(seen)

        target = actor if login is None else await self._target_user(session, batch, login)
        on_behalf = target.id != actor.id

        anchor = await self._anchor(session, actor, target, record)
        project = await session.get(Project, anchor.project_id) if anchor.project_id is not None else None
        try:
            await _usage.require_can_log(session, actor, target, project, None, request=batch.request)
        except AppError:
            if on_behalf:
                raise _refused() from None
            raise

        activity = await self._store(session, batch, record, anchor, target, result)
        result.activity_id = activity.id
        result.revision = activity.revision
        result.usage_entry_id = anchor.id
        if on_behalf and result.status != "unchanged":
            await self._audit_for_other(session, batch, activity, anchor, target)

    async def _target_user(self, session: AsyncSession, batch: _Batch, login: str) -> User:
        """The ``on_behalf_of`` user; refused or "not found" alike for every login (see the module docstring)."""
        if batch.for_others_anywhere is None:
            batch.for_others_anywhere = await _usage.may_log_for_others_anywhere(session, batch.actor)
        if not batch.for_others_anywhere:
            raise _refused()
        if login.lower() not in batch.users:
            batch.users[login.lower()] = await _usage.user_by_login(session, login)
        found = batch.users[login.lower()]
        if found is None:
            raise _usage_not_found()
        return found

    async def _store(
        self,
        session: AsyncSession,
        batch: _Batch,
        record: ActivityRecord,
        anchor: AiUsageEntry,
        target: User,
        result: ActivityResult,
    ) -> AgentWorkActivity:
        """Insert or replace the target user's activity with the record's key; sets ``result.status``."""
        actor = batch.actor
        existing = (
            await session.execute(
                select(AgentWorkActivity).where(
                    AgentWorkActivity.user_id == target.id,
                    AgentWorkActivity.idempotency_key == record.idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None and existing.reporter_user_id != actor.id:
            raise RecordRejectedError(
                "key_conflict",
                "This idempotency key belongs to an activity another account reported",
                "idempotency_key",
            )

        values = self._values(record, anchor)
        if existing is None:
            activity = AgentWorkActivity(
                user_id=target.id,
                reporter_user_id=actor.id,
                reporter_api_key_id=batch.api_key_id,
                idempotency_key=record.idempotency_key,
                revision=1,
                **values,
            )
            session.add(activity)
            result.status = "created"
        elif all(getattr(existing, name) == value for name, value in values.items()):
            activity = existing
            result.status = "unchanged"
        else:
            activity = existing
            # A resend may move it to another anchor and client session: the one it leaves is rebuilt too.
            queue_rebuild(session, existing.user_id, existing.external_session_id)
            for name, value in values.items():
                setattr(activity, name, value)
            activity.revision = existing.revision + 1
            result.status = "updated"
        await session.flush()
        if result.status != "unchanged":
            # Its client session's agent session rows are rebuilt once the batch commits.
            queue_rebuild(session, activity.user_id, activity.external_session_id)
        return activity

    async def _anchor(self, session: AsyncSession, actor: User, target: User, record: ActivityRecord) -> AiUsageEntry:
        """The usage entry ``usage_key`` names, checked against the record (see the module docstring)."""
        anchor = (
            await session.execute(
                select(AiUsageEntry).where(
                    AiUsageEntry.user_id == target.id, AiUsageEntry.idempotency_key == record.usage_key
                )
            )
        ).scalar_one_or_none()
        if anchor is None:
            raise _usage_not_found()
        if anchor.reporter_user_id != actor.id:
            if target.id != actor.id:
                # For someone else this says nothing more than a missing entry would.
                raise _usage_not_found()
            raise RecordRejectedError(
                "key_conflict", "The usage entry usage_key names was reported by another account", "usage_key"
            )
        if (
            anchor.tool_slug != record.tool
            or anchor.usage_date != record.usage_date
            or anchor.external_session_id != record.session_id
        ):
            raise RecordRejectedError(
                "invalid_record",
                "The usage entry usage_key names has another tool, session_id or usage_date than this record",
                "usage_key",
            )
        return anchor

    @staticmethod
    def _values(record: ActivityRecord, anchor: AiUsageEntry) -> dict[str, Any]:
        """Every stored column a record sets; equal values on a resend mean ``unchanged``."""
        values: dict[str, Any] = {
            "usage_entry_id": anchor.id,
            "tool_slug": record.tool,
            "external_session_id": record.session_id,
            "thread": record.thread,
            "thread_kind": record.thread_kind,
            "usage_date": record.usage_date,
            "level": record.level,
            "activity_version": record.activity_version,
            "categories": record.categories,
            "timeline": record.timeline,
            "details": record.details,
        }
        values.update({name: getattr(record, name) for name in COUNTER_COLUMNS})
        return values

    async def _audit_for_other(
        self,
        session: AsyncSession,
        batch: _Batch,
        activity: AgentWorkActivity,
        anchor: AiUsageEntry,
        target: User,
    ) -> None:
        # An audit write never breaks the change it records.
        try:
            await _audit.log_ai_usage_change(
                session,
                AuditEvent.AI_USAGE_ACTIVITY_REPORTED_FOR_OTHER,
                user_id=batch.actor.id,
                details={
                    "activity_id": activity.id,
                    "entry_id": anchor.id,
                    "target_user_id": target.id,
                    "target_login": target.login,
                    "tool": activity.tool_slug,
                    "usage_date": activity.usage_date.isoformat(),
                    "level": activity.level,
                    "thread_kind": activity.thread_kind,
                    "revision": activity.revision,
                },
                resource_id=activity.id,
                project_id=anchor.project_id,
                request=batch.request,
                resource_type="agent_work_activity",
            )
        except Exception:
            logger.exception("Failed to write the %s audit event", AuditEvent.AI_USAGE_ACTIVITY_REPORTED_FOR_OTHER)
