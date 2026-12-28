"""Running timers and conversion of elapsed time into time entries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.time_entry import ActiveTimer, TimeEntry, TimeEntryActivity
from specivo.models.user import User
from specivo.services.api_key_scope import project_in_scope
from specivo.services.time_entry_service import MANUAL_ORIGIN, TimeEntryOrigin, TimeEntryService

# ---------------------------------------------------------------------------
# Timer calculation helper (module-level for unit testing)
# ---------------------------------------------------------------------------

_MAX_TIMER_HOURS: Decimal | None = None


def _get_max_timer_hours() -> Decimal:
    global _MAX_TIMER_HOURS
    if _MAX_TIMER_HOURS is None:
        _MAX_TIMER_HOURS = Decimal(str(get_settings().timer_max_hours))
    return _MAX_TIMER_HOURS


def _compute_elapsed_hours(started_at: datetime, now: datetime) -> Decimal:
    """Compute elapsed hours between two datetimes.

    Caps at 12 hours for overnight protection.
    Returns Decimal with 2 decimal places.
    """
    elapsed_seconds = (now - started_at).total_seconds()
    raw_hours = Decimal(str(elapsed_seconds)) / Decimal("3600")
    hours = raw_hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if hours > _get_max_timer_hours():
        return _get_max_timer_hours()

    return hours


@dataclass(frozen=True, slots=True)
class TimerSummary:
    """What the page header shows of a user's running timer.

    ``issue_key`` is set whenever the timer runs on an issue; ``subject`` only
    while the user can still see that issue.
    """

    project_key: str
    issue_id: int | None
    issue_key: str | None
    subject: str | None
    started_at: datetime
    elapsed_seconds: int


@dataclass(frozen=True, slots=True)
class ReplacedTimer:
    """The timer that was running when another one was started.

    ``entry`` is the time entry its time was logged as, or None when the user
    could no longer log time where it ran and it was discarded instead.
    ``issue_key`` is set whenever it ran on an issue, as in ``TimerSummary``:
    it was the user's own timer.
    """

    project_id: int
    project_key: str
    issue_id: int | None
    issue_key: str | None
    entry: TimeEntry | None


class TimeEntryTimerService:
    """Read and manage running timers."""

    def __init__(self) -> None:
        self._entries = TimeEntryService()

    async def get_current_timer(self, session: AsyncSession, user: User) -> ActiveTimer | None:
        """Get the current active timer for the user.

        A timer running in a project outside the authenticating API key's
        project limit is not reported.
        """
        timer = await self._get_timer_row(session, user)
        if timer is not None and not project_in_scope(timer.project_id):
            return None
        return timer

    async def timer_summary(self, session: AsyncSession, user: User) -> TimerSummary | None:
        """Return what the page header shows of *user*'s running timer, or None.

        One query loads the timer with its project and issue. The issue's
        subject is left out when the user can no longer see the issue
        (``IssueService.is_visible``, which needs the user's roles there: one
        more query unless they are cached already); its key stays, since the
        user started the timer there. A timer outside the authenticating API
        key's project limit is not reported, as in ``get_current_timer``.
        """
        if user.is_anonymous:
            return None
        stmt = (
            select(ActiveTimer.started_at, Project, Issue)
            .select_from(ActiveTimer)
            .join(Project, Project.id == ActiveTimer.project_id)
            .outerjoin(Issue, Issue.id == ActiveTimer.issue_id)
            .where(ActiveTimer.user_id == user.id, Project.deleting_at.is_(None))
        )
        row = (await session.execute(stmt)).first()
        if row is None:
            return None
        started_at, project, issue = row
        if not project_in_scope(project.id):
            return None

        issue_key: str | None = None
        subject: str | None = None
        if issue is not None:
            from specivo.services.issue_service import IssueService

            issue_key = issue.display_key
            if await IssueService().is_visible(session, issue, user):
                subject = issue.subject

        elapsed = int((utcnow() - started_at).total_seconds())
        return TimerSummary(
            project_key=project.key,
            issue_id=issue.id if issue is not None else None,
            issue_key=issue_key,
            subject=subject,
            started_at=started_at,
            elapsed_seconds=max(0, elapsed),
        )

    async def _get_timer_row(self, session: AsyncSession, user: User) -> ActiveTimer | None:
        stmt = select(ActiveTimer).where(ActiveTimer.user_id == user.id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def start_timer_replacing(
        self,
        session: AsyncSession,
        user: User,
        project_id: int,
        issue_id: int | None = None,
        comments: str | None = None,
        *,
        request: Request | None = None,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> tuple[ActiveTimer, ReplacedTimer | None]:
        """Start a timer and report what happened to the previous timer, if any.

        Log the old timer with the default activity if the user can still log
        time where it ran. Discard it without a time entry if that permission
        no longer holds. Refuse replacement if the API key cannot reach the
        old timer's project.
        """
        project = await session.get(Project, project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} not found")
        await self._entries.require_can_log(session, user, project, issue_id, request=request)

        existing = await self._get_timer_row(session, user)
        if existing is not None and not project_in_scope(existing.project_id):
            # Neither stop nor discard a timer this key cannot reach.
            raise PermissionDeniedError(
                "A timer is already running in a project this API key cannot reach; stop it there first."
            )
        replaced: ReplacedTimer | None = None
        if existing is not None:
            old_project = await session.get(Project, existing.project_id)
            old_issue = await session.get(Issue, existing.issue_id) if existing.issue_id is not None else None
            old_project_id, old_issue_id = existing.project_id, existing.issue_id
            entry: TimeEntry | None = None
            if await self._timer_still_allowed(session, user, existing):
                entry = await self._stop_timer_internal(session, user, existing, origin=origin)
            else:
                await session.delete(existing)
                await session.flush()
            replaced = ReplacedTimer(
                project_id=old_project_id,
                project_key=old_project.key if old_project is not None else str(old_project_id),
                issue_id=old_issue_id,
                issue_key=old_issue.display_key if old_issue is not None else None,
                entry=entry,
            )

        timer = ActiveTimer(
            user_id=user.id,
            project_id=project_id,
            issue_id=issue_id,
            started_at=utcnow(),
            comments=comments,
        )
        session.add(timer)
        await session.flush()
        await session.refresh(timer)
        return timer, replaced

    async def stop_timer(
        self,
        session: AsyncSession,
        user: User,
        activity_id: int,
        comments: str | None = None,
        *,
        request: Request | None = None,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> TimeEntry:
        """Stop the current timer and create a time entry written the way *origin* says.

        *comments*, when given, replace the comment the timer was started with.
        The stopping call is the writer: where the timer was started does not
        matter.
        Raises NotFoundError if no active timer. Permissions may have changed
        since the timer started, so they are checked again before anything is
        written: when the user may no longer log time on the timer's project
        or issue, the timer is discarded (and that is committed) and the
        refusal is raised, so a timer that cannot be logged never lingers.
        """
        timer = await self.get_current_timer(session, user)
        if timer is None:
            raise NotFoundError("No active timer")

        # Validate activity
        activity = await session.get(TimeEntryActivity, activity_id)
        if activity is None or not activity.active:
            raise ValidationError(
                message=f"Activity {activity_id} not found or inactive",
                field="activity_id",
            )

        try:
            await self._require_timer_allowed(session, user, timer, request=request)
        except AppError as exc:
            await session.delete(timer)
            await session.commit()
            exc.message = f"{exc.message}. The timer was discarded without logging time."
            raise

        return await self._stop_timer_internal(
            session, user, timer, activity_id=activity_id, comments=comments, origin=origin
        )

    async def discard_timer(self, session: AsyncSession, user: User) -> ActiveTimer:
        """Delete *user*'s running timer without logging time, and return it.

        Raises NotFoundError if no active timer (one outside the authenticating
        API key's project limit included). Needs no permission: discarding
        writes nothing, and a user may always drop their own timer.
        """
        timer = await self.get_current_timer(session, user)
        if timer is None:
            raise NotFoundError("No active timer")
        await session.delete(timer)
        await session.flush()
        return timer

    async def _require_timer_allowed(
        self, session: AsyncSession, user: User, timer: ActiveTimer, *, request: Request | None = None
    ) -> None:
        """Raise unless *user* may still log time where *timer* runs."""
        project = await session.get(Project, timer.project_id)
        if project is None:
            raise NotFoundError(f"Project {timer.project_id} not found")
        await self._entries.require_can_log(session, user, project, timer.issue_id, request=request)

    async def _timer_still_allowed(self, session: AsyncSession, user: User, timer: ActiveTimer) -> bool:
        try:
            await self._require_timer_allowed(session, user, timer)
        except AppError:
            return False
        return True

    async def _stop_timer_internal(
        self,
        session: AsyncSession,
        user: User,
        timer: ActiveTimer,
        activity_id: int | None = None,
        comments: str | None = None,
        *,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> TimeEntry:
        """Internal: stop a timer, create time entry, delete timer."""
        now = utcnow()
        hours = _compute_elapsed_hours(timer.started_at, now)

        # If no activity_id provided (auto-stop), use default activity
        if activity_id is None:
            default_activity = await self._entries.default_activity(session)
            if default_activity is None:
                raise ValidationError(
                    message="No active activities available",
                    field="activity_id",
                )
            activity_id = default_activity.id

        comments = comments or timer.comments
        if hours == _get_max_timer_hours():
            cap_note = " [auto-capped at 12h]"
            comments = f"{comments}{cap_note}" if comments else cap_note.strip()

        entry = TimeEntry(
            project_id=timer.project_id,
            issue_id=timer.issue_id,
            user_id=user.id,
            activity_id=activity_id,
            hours=hours,
            comments=comments,
            spent_on=now.date(),
            is_billable=False,
            source=origin.source,
            api_key_id=origin.api_key_id,
            agent_session_id=origin.agent_session_id,
        )
        session.add(entry)

        # Delete the timer
        await session.delete(timer)
        await session.flush()
        await session.refresh(entry)
        return entry
