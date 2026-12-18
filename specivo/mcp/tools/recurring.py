"""MCP tools: recurring issue patterns and their occurrences."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.error_text import describe_error
from specivo.core.exceptions import ValidationError
from specivo.core.utils import utcnow
from specivo.mcp.tools._common import _get_project, _log_tool, _recurring_pattern_svc, _require_permission
from specivo.mcp.untrusted import one_line
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.schemas.recurring_pattern import RecurringPatternCreate, RecurringPatternUpdate
from specivo.services.recurring_skip_reasons import may_see_skip_detail, skip_reason_text, skip_views
from specivo.services.security_audit_service import AuditEvent

logger = logging.getLogger(__name__)


def _parse_byday(byday: str | None) -> list[str] | None:
    """Parse a comma-separated BYDAY string into a list of weekday tokens.

    Accepts forms like ``"MO,WE,FR"`` or ``"1MO,-1FR"``. Tokens are upper-cased
    and stripped; an empty/None input yields None (leave unset).
    """
    if not byday:
        return None
    tokens = [tok.strip().upper() for tok in byday.split(",") if tok.strip()]
    return tokens or None


def _parse_occurrence_at(value: str) -> datetime:
    """Parse an ISO-8601 datetime string into a tz-aware UTC-comparable datetime.

    A naive input is interpreted as UTC. Raises ValueError on a bad string,
    which reaches the agent as a tool error.
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


async def _resolve_pattern_in_project(
    session: AsyncSession,
    project: Project,
    pattern_id: int,
    user: User,
) -> RecurringPattern:
    """Fetch a pattern of *project* that *user* may see.

    Raises NotFoundError, the same for a missing pattern, one of another
    project and one hidden from *user* (``pattern_visibility``).
    """
    return await _recurring_pattern_svc.get_visible(session, project, pattern_id, user)


async def _resolve_pattern_for_write(
    session: AsyncSession,
    project: Project,
    pattern_id: int,
    user: User,
) -> RecurringPattern:
    """:func:`_resolve_pattern_in_project` for a write: the "on behalf of" guard first (``get_for_write``)."""
    return await _recurring_pattern_svc.get_for_write(session, project, pattern_id, user)


async def _list_recurring_patterns(session: AsyncSession, user: User, project_key: str) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "view_issues")
    patterns = await _recurring_pattern_svc.list_for_project(session, project, user)
    lines = [f"Recurring patterns for {project.key} ({len(patterns)} total):", ""]
    now = utcnow()
    for p in patterns:
        state = "enabled" if p.enabled else "disabled"
        rule = f"{p.freq}/{p.rrule_interval}"
        # Cheap next-occurrence hint: expand a short window from now.
        next_hint = ""
        try:
            window_end = now + timedelta(days=p.creation_lead_time_days)
            occ = await _recurring_pattern_svc.upcoming_occurrences(session, p, now, window_end)
            if occ:
                next_hint = f"  next: {occ[0].isoformat()}"
        except Exception as exc:  # noqa: BLE001 - only a hint: the list still answers; logged
            logger.warning("Next occurrence of recurring pattern %d failed: %s", p.id, describe_error(exc))
            next_hint = ""
        lines.append(f"  [{p.id}] {one_line(p.name)} ({rule}, {p.anchor_mode}, {state}){next_hint}")
    if not patterns:
        lines.append("  (none)")
    await _log_tool(
        session,
        user,
        AuditEvent.RECURRING_PATTERNS_LISTED,
        "list_recurring_patterns",
        {"project_key": project_key},
        project_id=project.id,
    )
    return "\n".join(lines)


async def _create_recurring_pattern(  # noqa: PLR0913
    session: AsyncSession,
    user: User,
    project_key: str,
    name: str,
    template_subject: str,
    template_tracker_id: int,
    freq: str,
    dtstart: str,
    rrule_interval: int = 1,
    byday: str | None = None,
    rrule_count: int | None = None,
    rrule_raw: str | None = None,
    anchor_mode: str = "fixed",
    base_date_strategy: str = "scheduled",
    timezone: str = "UTC",
    template_description: str | None = None,
    template_priority_id: int | None = None,
    template_assigned_to_id: int | None = None,
    creation_lead_time_days: int = 30,
    enabled: bool = True,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "manage_recurring_tasks")
    try:
        data = RecurringPatternCreate(
            name=name,
            template_subject=template_subject,
            template_tracker_id=template_tracker_id,
            template_description=template_description,
            template_priority_id=template_priority_id,
            template_assigned_to_id=template_assigned_to_id,
            freq=freq,
            rrule_interval=rrule_interval,
            byday=_parse_byday(byday),
            rrule_count=rrule_count,
            rrule_raw=rrule_raw,
            anchor_mode=anchor_mode,
            base_date_strategy=base_date_strategy,
            dtstart=_parse_occurrence_at(dtstart),
            timezone=timezone,
            creation_lead_time_days=creation_lead_time_days,
            enabled=enabled,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    pattern = await _recurring_pattern_svc.create(session, project, data, user)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.RECURRING_PATTERN_CREATED,
        "create_recurring_pattern",
        # The pattern's id only: a private pattern's name must not reach whoever reads the audit trail.
        {"project_key": project_key, "pattern_id": pattern.id},
        project_id=project.id,
    )
    return f"Created recurring pattern '{one_line(pattern.name)}' (ID: {pattern.id}) in {project.key}."


async def _update_recurring_pattern(  # noqa: C901, PLR0913
    session: AsyncSession,
    user: User,
    project_key: str,
    pattern_id: int,
    name: str | None = None,
    template_subject: str | None = None,
    template_description: str | None = None,
    freq: str | None = None,
    rrule_interval: int | None = None,
    byday: str | None = None,
    rrule_count: int | None = None,
    rrule_raw: str | None = None,
    anchor_mode: str | None = None,
    base_date_strategy: str | None = None,
    dtstart: str | None = None,
    timezone: str | None = None,
    creation_lead_time_days: int | None = None,
    enabled: bool | None = None,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "manage_recurring_tasks")
    pattern = await _resolve_pattern_for_write(session, project, pattern_id, user)

    # Build the update from only the provided fields (PATCH semantics).
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if template_subject is not None:
        updates["template_subject"] = template_subject
    if template_description is not None:
        updates["template_description"] = template_description
    if freq is not None:
        updates["freq"] = freq
    if rrule_interval is not None:
        updates["rrule_interval"] = rrule_interval
    if byday is not None:
        updates["byday"] = _parse_byday(byday)
    if rrule_count is not None:
        updates["rrule_count"] = rrule_count
    if rrule_raw is not None:
        updates["rrule_raw"] = rrule_raw
    if anchor_mode is not None:
        updates["anchor_mode"] = anchor_mode
    if base_date_strategy is not None:
        updates["base_date_strategy"] = base_date_strategy
    if dtstart is not None:
        updates["dtstart"] = _parse_occurrence_at(dtstart)
    if timezone is not None:
        updates["timezone"] = timezone
    if creation_lead_time_days is not None:
        updates["creation_lead_time_days"] = creation_lead_time_days
    if enabled is not None:
        updates["enabled"] = enabled

    # Optimistic locking: the tool just loaded the pattern, so pass its current
    # lock_version. The schema requires it (mirroring the web/REST edit path);
    # a stale version raises ConflictError, surfaced to the agent as an error.
    updates["lock_version"] = pattern.lock_version

    try:
        data = RecurringPatternUpdate(**updates)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    pattern = await _recurring_pattern_svc.update(session, pattern, data, user)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.RECURRING_PATTERN_UPDATED,
        "update_recurring_pattern",
        {"project_key": project_key, "pattern_id": pattern_id},
        project_id=project.id,
    )
    return f"Updated recurring pattern '{one_line(pattern.name)}' (ID: {pattern.id})."


async def _delete_recurring_pattern(
    session: AsyncSession,
    user: User,
    project_key: str,
    pattern_id: int,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "manage_recurring_tasks")
    pattern = await _resolve_pattern_for_write(session, project, pattern_id, user)
    name = pattern.name
    await _recurring_pattern_svc.delete(session, pattern, user)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.RECURRING_PATTERN_DELETED,
        "delete_recurring_pattern",
        {"project_key": project_key, "pattern_id": pattern_id},
        project_id=project.id,
    )
    return f"Deleted recurring pattern '{one_line(name)}' (ID: {pattern_id}) from {project_key}."


async def _take_over_recurring_pattern(session: AsyncSession, user: User, project_key: str, pattern_id: int) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "manage_recurring_tasks")
    pattern = await _resolve_pattern_for_write(session, project, pattern_id, user)

    def state() -> tuple[int | None, ...]:
        return (pattern.author_id, pattern.author_person_id, pattern.last_written_by_id, pattern.last_writer_person_id)

    previous = state()
    # The service audits the change (``recurring_pattern_taken_over``); taking over one's own pattern changes
    # nothing, unless the person recorded for the author or a stopped last writer needs resetting.
    pattern = await _recurring_pattern_svc.take_over(session, pattern, user, lock_version=pattern.lock_version)
    await session.flush()
    if previous == state():
        return f"You are already the author of recurring pattern '{one_line(pattern.name)}' (ID: {pattern.id})."
    return f"You are now the author of recurring pattern '{one_line(pattern.name)}' (ID: {pattern.id})."


async def _skip_recurrence_occurrence(
    session: AsyncSession,
    user: User,
    project_key: str,
    pattern_id: int,
    occurrence_at: str,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "manage_recurring_tasks")
    pattern = await _resolve_pattern_for_write(session, project, pattern_id, user)
    try:
        occurrence = _parse_occurrence_at(occurrence_at)
    except ValueError as exc:
        raise ValidationError(f"invalid occurrence_at: {exc}", field="occurrence_at") from exc
    await _recurring_pattern_svc.skip_occurrence(session, pattern, occurrence, user)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.RECURRENCE_OCCURRENCE_SKIPPED,
        "skip_recurrence_occurrence",
        {"project_key": project_key, "pattern_id": pattern_id, "occurrence_at": occurrence.isoformat()},
        project_id=project.id,
    )
    name = one_line(pattern.name)
    return f"Skipped occurrence {occurrence.isoformat()} for recurring pattern '{name}' (ID: {pattern_id})."


async def _list_recurrence_occurrences(
    session: AsyncSession,
    user: User,
    project_key: str,
    pattern_id: int,
    days: int | None = None,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "view_issues")
    pattern = await _resolve_pattern_in_project(session, project, pattern_id, user)

    window_days = _recurring_pattern_svc.preview_window_days(pattern, days)
    now = utcnow()
    occurrences = await _recurring_pattern_svc.upcoming_occurrences(
        session, pattern, now, now + timedelta(days=window_days)
    )

    lines = [
        f"Upcoming occurrences for '{one_line(pattern.name)}' (ID: {pattern_id}), "
        f"next {window_days} days ({len(occurrences)} total):",
        "",
    ]
    for occ in occurrences:
        lines.append(f"  {occ.isoformat()}")  # noqa: PERF401
    if not occurrences:
        lines.append("  (none)")
    detailed = await may_see_skip_detail(session, user, project.id)
    skipped = skip_views(await _recurring_pattern_svc.skipped_occurrences(session, pattern), detailed=detailed)
    if skipped:
        lines += ["", f"Skipped occurrences (newest {len(skipped)}, reason after the date):"]
        lines += [f"  {skip.occurrence_at.isoformat()}  {skip_reason_text(skip)}" for skip in skipped]

    await _log_tool(
        session,
        user,
        AuditEvent.RECURRENCE_OCCURRENCES_LISTED,
        "list_recurrence_occurrences",
        {"project_key": project_key, "pattern_id": pattern_id, "days": window_days},
        project_id=project.id,
    )
    return "\n".join(lines)
