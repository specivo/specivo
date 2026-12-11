"""RecurringPatternService — CRUD, edit-scope and (inherited) generation of recurring patterns.

This is the stateful counterpart to the pure ``recurrence`` engine: it adapts an
ORM :class:`~specivo.models.recurring_pattern.RecurringPattern` into the engine's
frozen :class:`~specivo.services.recurrence.RecurrenceSpec`. Generation (the
look-ahead window, idempotency, date offsets, carry-over) lives in
:class:`~specivo.services.recurring_generation.RecurringGenerator`, which this
service inherits.

The "on behalf of" guard
    Every write here (create, update, delete, and the occurrence ops skip,
    override and split) runs ``agent_write_guard.recurring_pattern_write``
    first: an agent working for a person may change a project's recurring
    patterns only when that person holds ``manage_recurring_tasks`` there
    (403 ``on_behalf_of_not_permitted``, audited, nothing stored). The actor's
    own permission stays the entry point's check. A pattern has no template
    parent issue, so there is no item to check beyond the project. A privacy
    other than the template tracker's default takes the person's
    ``set_issues_private`` too (``issue_privacy.resolve``), and an
    assignee (default, rotation, override) is judged for the person by the
    assignee rule itself (``issue_assignees``).

Handing a series over
    Generated issues are written as the pattern's author, and generation
    stops while the author is not active or may not add issues in the
    project (``recurring_generation``). :meth:`RecurringPatternService.take_over`
    lets someone who manages the project's recurring tasks make themselves
    the author, held to their own rights (and an agent's to its person's).

Who a write makes the author, and the last writer
    Create and take-over make the caller the author; so does a split, for
    the new series (the old one, cut at the boundary, keeps its author). A
    plain update keeps the author. Each of these, and an occurrence
    override, records the caller as the pattern's ``last_written_by_id``: when that is an agent working for
    a person other than the author, generation checks that person too
    (``recurring_generation``), so an agent's edit of someone else's series
    stops counting once its person loses access.

    Each of them also records the person the caller works for at that
    moment (:func:`record_writer`): ``last_writer_person_id``, and
    ``author_person_id`` when the caller becomes the author. An update by an
    agent author that now works for another person is a fresh save for that
    person: it needs the author's rights (like a take-over), records the
    new person and is audited as a take-over (``recurring_pattern_taken_over``).
    An occurrence override never changes the author's person. Generation
    acts for the recorded person and skips while the agent works for
    somebody else (``recurring_refusal``).

Skips and overrides of generated occurrences
    A skip or override of an occurrence already generated acts on its issue
    only when the caller may see it, and for an agent, its person too
    (``occurrence_issues``). Otherwise the skip or override is recorded, the
    issue is left alone and its id is not returned (an agent whose person
    may not see it is audited as refused). Every field of an override is
    checked when it is saved (``recurring_override``, 422, nothing stored).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.schemas.issue import IssueUpdate
from specivo.schemas.recurring_pattern import OccurrenceOverride, RecurringPatternCreate, RecurringPatternUpdate
from specivo.services import (
    acting_principal,
    agent_write_guard,
    issue_privacy,
    pattern_visibility,
    recurring_refusal,
)
from specivo.services.issue_assignees import assignable_ids, check_assignee
from specivo.services.issue_priorities import require_priority
from specivo.services.markdown_budget import check_markdown_length
from specivo.services.metadata_schema_service import MetadataSchemaService
from specivo.services.occurrence_issues import occurrence_issue, seen_latest_generated
from specivo.services.permission_service import Permission, check_permission
from specivo.services.recurrence import RecurrenceSpec, expand_occurrences
from specivo.services.recurring_generation import RecurringGenerator
from specivo.services.recurring_override import OccurrenceChange, checked_override_payload
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.workflow_service import WorkflowService

logger = logging.getLogger(__name__)

# A short validation window used purely to surface incoherent recurrence rules
# at create/update time (the engine raises ValueError on a bad spec).
_VALIDATION_WINDOW_DAYS = 1


def record_writer(pattern: RecurringPattern, actor: User) -> None:
    """Record *actor* as *pattern*'s last writer, with the person it works for now (module docstring).

    The person recorded for the author is left alone: only an update by the
    author itself, a take-over, a create or a split changes it
    (:meth:`RecurringPatternService.update`, :meth:`RecurringPatternService.take_over`).
    """
    pattern.last_written_by_id = actor.id
    pattern.last_writer_person_id = acting_principal.account_person_id(actor)


class RecurringPatternService(RecurringGenerator):
    """Service layer for recurring patterns and their generated issues."""

    def __init__(self) -> None:
        # Composed sub-services, mirroring how IssueService composes its own.
        super().__init__()
        self._metadata_schema_service = MetadataSchemaService()

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        project: Project,
        data: RecurringPatternCreate,
        author: User,
    ) -> RecurringPattern:
        """Create a recurring pattern after validating its rule and metadata, with *author* (the caller) as its author.

        *author* is also recorded as its last writer (module docstring).

        - ``template_metadata`` is validated against the project/tracker schemas.
        - The recurrence rule is validated for coherence (engine ValueError ->
          ValidationError).
        - ``template_assigned_to_id`` must be someone the actor may assign the
          project's issues to (``issue_assignees.check_assignee``, 422), and
          ``assignee_rotation.user_ids`` is filtered to such people.
        - ``is_private`` None takes the template tracker's
          ``private_by_default``; overriding it needs ``set_issues_private``
          (``issue_privacy.resolve``), for an agent's person too.
          Generated issues then carry the pattern's stored value, so every
          path that stores one checks it here or in :meth:`update` (and the
          generator asks an agent's person again before each run).
        - An agent working for a person needs that person to hold
          ``manage_recurring_tasks`` in the project (see the module docstring).
        - The author needs ``add_issues`` there too (generation needs it), for
          a split as well (:meth:`_require_author_rights`).
        """
        await agent_write_guard.recurring_pattern_write(session, author, project.id)
        await self._require_author_rights(session, project, author)
        await self._check_template_status(
            session, project.id, data.template_tracker_id, data.template_status_id, author
        )
        check_markdown_length(data.template_description, "template_description")
        if data.template_priority_id is not None:
            await require_priority(session, data.template_priority_id, field="template_priority_id")
        await self._metadata_schema_service.validate_metadata(
            session, project.id, data.template_tracker_id, data.template_metadata
        )
        is_private = await issue_privacy.resolve(session, project, data.template_tracker_id, data.is_private, author)
        dtstart = self._anchor_dtstart(data.dtstart, data.timezone)
        self._validate_rule(
            freq=data.freq,
            dtstart=dtstart,
            timezone=data.timezone,
            interval=data.rrule_interval,
            byday=data.byday,
            bymonthday=data.bymonthday,
            bymonth=data.bymonth,
            bysetpos=data.bysetpos,
            count=data.rrule_count,
            until=data.until,
            working_day_adjustment=data.working_day_adjustment,
            working_days=data.working_days,
            holiday_calendar=data.holiday_calendar,
            rrule_raw=data.rrule_raw,
        )

        if data.template_assigned_to_id is not None:
            await check_assignee(
                session, project, data.template_assigned_to_id, author, field="template_assigned_to_id"
            )
        rotation = await self._filter_rotation(session, project, data.assignee_rotation, author)

        pattern = RecurringPattern(
            project_id=project.id,
            author_id=author.id,
            author_person_id=acting_principal.account_person_id(author),
            last_written_by_id=author.id,
            last_writer_person_id=acting_principal.account_person_id(author),
            name=data.name,
            enabled=data.enabled,
            template_tracker_id=data.template_tracker_id,
            template_status_id=data.template_status_id,
            template_priority_id=data.template_priority_id,
            template_category_id=data.template_category_id,
            template_assigned_to_id=data.template_assigned_to_id,
            template_fixed_version_id=data.template_fixed_version_id,
            template_sprint_id=data.template_sprint_id,
            template_subject=data.template_subject,
            template_description=data.template_description,
            template_estimated_hours=data.template_estimated_hours,
            template_metadata=data.template_metadata,
            is_private=is_private,
            freq=data.freq,
            rrule_interval=data.rrule_interval,
            byday=data.byday,
            bymonthday=data.bymonthday,
            bymonth=data.bymonth,
            bysetpos=data.bysetpos,
            rrule_count=data.rrule_count,
            until=data.until,
            rrule_raw=data.rrule_raw,
            anchor_mode=data.anchor_mode,
            base_date_strategy=data.base_date_strategy,
            dtstart=dtstart,
            timezone=data.timezone,
            working_day_adjustment=data.working_day_adjustment,
            working_days=data.working_days,
            holiday_calendar=data.holiday_calendar,
            creation_lead_time_days=data.creation_lead_time_days,
            carry_over=data.carry_over,
            reset_checklist=data.reset_checklist,
            assignee_rotation=rotation,
            rotation_index=0,
            start_offset_days=data.start_offset_days,
            due_offset_days=data.due_offset_days,
        )
        session.add(pattern)
        await session.flush()
        logger.info("Created recurring pattern %d (%s) for project %d", pattern.id, pattern.name, project.id)
        return pattern

    async def get_visible(
        self, session: AsyncSession, project: Project, pattern_id: int, reader: User
    ) -> RecurringPattern:
        """Pattern *pattern_id* of *project* if *reader* may see it; else 404, the same as an unknown id.

        The read rule is ``pattern_visibility`` (a private pattern is seen like
        its private issues; an agent acting for a person by the stricter of
        both). Every path that loads a pattern for a caller goes through here,
        writes included, so a hidden pattern's existence is never revealed.
        """
        return await pattern_visibility.get_visible(session, reader, project, pattern_id)

    async def get_for_write(
        self, session: AsyncSession, project: Project, pattern_id: int, actor: User
    ) -> RecurringPattern:
        """:meth:`get_visible` for a write (update, delete, an occurrence op, take-over) by *actor*.

        The "on behalf of" guard runs first: it judges the project, not the
        pattern, so an agent whose person may not manage the project's
        recurring tasks gets the same audited 403 for any id, and only then
        does a pattern hidden from either of them answer 404.
        """
        await agent_write_guard.recurring_pattern_write(session, actor, project.id)
        return await self.get_visible(session, project, pattern_id, actor)

    async def list_for_project(self, session: AsyncSession, project: Project, reader: User) -> list[RecurringPattern]:
        """The patterns of *project* that *reader* may see (``pattern_visibility``), newest first."""
        return await pattern_visibility.list_visible(session, reader, project)

    @staticmethod
    async def latest_generated_seen(session: AsyncSession, reader: User, patterns: list[RecurringPattern]) -> set[int]:
        """Ids of *patterns* whose ``last_generated_occurrence_at`` *reader* may be shown (``occurrence_issues``)."""
        return await seen_latest_generated(session, reader, patterns)

    async def update(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        data: RecurringPatternUpdate,
        actor: User,
    ) -> RecurringPattern:
        """Apply a partial update to the pattern's template / rule.

        Privacy: when the update changes ``is_private`` or the template
        tracker, the resulting value is resolved against the new tracker's
        ``private_by_default`` for *actor* (``issue_privacy.resolve``).
        A value that differs from that default needs ``set_issues_private``,
        so switching tracker cannot dodge a private default either. Generated
        issues trust the stored value.

        IMPORTANT — "edit affects future only": a plain update mutates the
        template and recurrence rule, but it does NOT rewrite issues that have
        already been materialised (open or otherwise). Already-generated
        instances keep the values they were born with; only occurrences not yet
        materialised pick up the new template. To change an in-flight series'
        going-forward behaviour while preserving history, use
        :meth:`split_from` (this-and-future). To touch a single occurrence, use
        :meth:`override_occurrence`.

        Optimistic locking: ``data.lock_version`` must match the pattern's
        current ``lock_version`` or a :class:`ConflictError` (409) is raised —
        mirroring :meth:`IssueService.update`. This makes concurrent edits
        safe: the second writer sees a clear conflict instead of clobbering the
        first writer's change.

        An agent working for a person needs that person to hold
        ``manage_recurring_tasks`` in the project (module docstring).

        The author stays; *actor* becomes the pattern's last writer, so an
        agent's edit of someone else's series is checked for its person at
        generation (module docstring).
        """
        await agent_write_guard.recurring_pattern_write(session, actor, pattern.project_id)
        check_markdown_length(data.template_description, "template_description")
        if data.lock_version != pattern.lock_version:
            raise ConflictError(
                message=_("This pattern was changed by someone else. Reload and try again."),
                details={"current_lock_version": pattern.lock_version},
            )

        # ``lock_version`` is the optimistic-locking column managed by
        # SQLAlchemy's ``version_id_col``; it is never a writable field.
        updates = data.model_dump(exclude_unset=True, exclude={"lock_version"})

        # Validate the template keys this update changes, against the schemas
        # of the effective tracker. As for issues, keys left as they were are
        # not judged, so a schema tightened since the pattern was saved does
        # not block an unrelated edit.
        if "template_metadata" in updates or "template_tracker_id" in updates:
            tracker_id = updates.get("template_tracker_id", pattern.template_tracker_id)
            metadata = updates.get("template_metadata", pattern.template_metadata)
            await self._metadata_schema_service.validate_metadata(
                session,
                pattern.project_id,
                tracker_id,
                metadata or {},
                previous=pattern.template_metadata or {},
            )

        # Anchor a newly-supplied naive dtstart to the effective timezone (the
        # new one if it is also changing, otherwise the pattern's current one).
        if updates.get("dtstart") is not None:
            effective_tz = updates.get("timezone", pattern.timezone)
            updates["dtstart"] = self._anchor_dtstart(updates["dtstart"], effective_tz)

        # Re-validate the recurrence rule against the merged state.
        self._validate_rule(
            freq=updates.get("freq", pattern.freq),
            dtstart=updates.get("dtstart", pattern.dtstart),
            timezone=updates.get("timezone", pattern.timezone),
            interval=updates.get("rrule_interval", pattern.rrule_interval),
            byday=updates.get("byday", pattern.byday),
            bymonthday=updates.get("bymonthday", pattern.bymonthday),
            bymonth=updates.get("bymonth", pattern.bymonth),
            bysetpos=updates.get("bysetpos", pattern.bysetpos),
            count=updates.get("rrule_count", pattern.rrule_count),
            until=updates.get("until", pattern.until),
            working_day_adjustment=updates.get("working_day_adjustment", pattern.working_day_adjustment),
            working_days=updates.get("working_days", pattern.working_days),
            holiday_calendar=updates.get("holiday_calendar", pattern.holiday_calendar),
            rrule_raw=updates.get("rrule_raw", pattern.rrule_raw),
        )

        await self._resolve_update_privacy(session, pattern, updates, actor)

        await self._check_updated_template(session, pattern, updates, actor)

        for field, value in updates.items():
            setattr(pattern, field, value)
        record_writer(pattern, actor)
        if pattern.author_id == actor.id and pattern.author_person_id != acting_principal.account_person_id(actor):
            # An agent author saving its series for another person than before: a take-over for that person.
            project = await self._resolve_project(session, pattern.project_id)
            await self._require_authorship(session, project, pattern, actor)
            await self._make_author(session, project, pattern, actor)
        session.add(pattern)
        await session.flush()
        return pattern

    async def _check_updated_template(
        self, session: AsyncSession, pattern: RecurringPattern, updates: dict[str, Any], actor: User
    ) -> None:
        """A changed priority must exist and be active (422), a changed status or tracker meet the workflow
        (:meth:`_check_template_status`); then the assignees (:meth:`_check_updated_assignees`)."""
        priority_id = updates.get("template_priority_id")
        if priority_id is not None and priority_id != pattern.template_priority_id:
            await require_priority(session, priority_id, field="template_priority_id")
        tracker_id = updates.get("template_tracker_id") or pattern.template_tracker_id
        status_id = updates.get("template_status_id", pattern.template_status_id)
        if (tracker_id, status_id) != (pattern.template_tracker_id, pattern.template_status_id):
            await self._check_template_status(session, pattern.project_id, tracker_id, status_id, actor)
        await self._check_updated_assignees(session, pattern, updates, actor)

    async def _check_template_status(
        self, session: AsyncSession, project_id: int, tracker_id: int, status_id: int | None, actor: User
    ) -> None:
        """Refuse a template status the workflow forbids *actor* to create an issue in (422; 403 for an agent's person).

        Judged as a new issue's status (``WorkflowService.creation``): a
        transition from the tracker's default status. None (the default)
        always passes. Field rules are not judged here: a generated issue's
        values are known per occurrence, and the rules judge its later edits.
        """
        if status_id is not None:
            await WorkflowService().initial_status(session, project_id, tracker_id, status_id, None, actor)

    async def _check_updated_assignees(
        self, session: AsyncSession, pattern: RecurringPattern, updates: dict[str, Any], actor: User
    ) -> None:
        """A changed default assignee must be assignable (422); a changed rotation keeps only assignable people."""
        assignee = updates.get("template_assigned_to_id")
        changed = assignee is not None and assignee != pattern.template_assigned_to_id
        if not changed and "assignee_rotation" not in updates:
            return
        project = await session.get(Project, pattern.project_id)
        if project is None:
            raise NotFoundError(_("Project not found"))
        if changed and assignee is not None:
            await check_assignee(session, project, assignee, actor, field="template_assigned_to_id")
        if "assignee_rotation" in updates:
            updates["assignee_rotation"] = await self._filter_rotation(
                session, project, updates["assignee_rotation"], actor
            )

    async def _resolve_update_privacy(
        self, session: AsyncSession, pattern: RecurringPattern, updates: dict[str, Any], actor: User
    ) -> None:
        """Replace ``updates["is_private"]`` with the checked value, when privacy is affected."""
        requested = updates.pop("is_private", None)
        tracker_id = updates.get("template_tracker_id", pattern.template_tracker_id)
        tracker_changed = tracker_id != pattern.template_tracker_id
        if not tracker_changed and (requested is None or requested == pattern.is_private):
            return
        project = await self._resolve_project(session, pattern.project_id)
        # A tracker change keeps the current privacy unless a new one is given.
        updates["is_private"] = await issue_privacy.resolve(
            session,
            project,
            tracker_id,
            pattern.is_private if requested is None else requested,
            actor,
        )

    async def take_over(
        self, session: AsyncSession, pattern: RecurringPattern, actor: User, *, lock_version: int
    ) -> RecurringPattern:
        """Make *actor* the author of *pattern*: its later issues are written as them.

        For a series whose author left, lost access or should hand it on. The
        entry point checks *actor*'s ``manage_recurring_tasks``; here *actor*
        must also hold what an author needs at generation: ``add_issues`` in
        the project (403) and, when the pattern's privacy differs from its
        tracker's default, ``set_issues_private`` (``issue_privacy.resolve``,
        403). For an agent working for a person, that person must hold
        ``manage_recurring_tasks`` and ``add_issues`` too (403
        ``on_behalf_of_not_permitted``, audited). The assignee and the rotation
        roster need no check here: generation judges them for the author on
        every run. Skips the generator recorded stay skipped; the next due
        occurrence is generated. Optimistic locking as in :meth:`update`.
        Taking over one's own pattern changes nothing (but is refused like any
        other when the caller lacks those rights), unless the caller is an
        agent that now works for another person than the one the pattern
        records for it (the take-over records its current person, and the
        series resumes for them), or the last writer is an agent stopped by a
        reassignment (the take-over makes *actor* the last writer instead).
        A real take-over also makes *actor* the last writer (:func:`record_writer`).
        Audited as ``recurring_pattern_taken_over`` with the previous author
        and the person recorded for them.
        """
        await agent_write_guard.recurring_pattern_write(session, actor, pattern.project_id)
        if lock_version != pattern.lock_version:
            raise ConflictError(
                message=_("This pattern was changed by someone else. Reload and try again."),
                details={"current_lock_version": pattern.lock_version},
            )
        project = await self._resolve_project(session, pattern.project_id)
        await self._require_authorship(session, project, pattern, actor)
        if await self._already_authored(session, pattern, actor):
            return pattern
        await self._make_author(session, project, pattern, actor)
        return pattern

    @staticmethod
    async def _already_authored(session: AsyncSession, pattern: RecurringPattern, actor: User) -> bool:
        """Whether a take-over by *actor* would change nothing (:meth:`take_over`).

        True when *actor* is the author, recorded for the person it works for
        now, and the last writer is not an agent stopped by a reassignment
        (``on_behalf_of_reassigned``), which the take-over would clear.
        """
        if pattern.author_id != actor.id or pattern.author_person_id != acting_principal.account_person_id(actor):
            return False
        return not await recurring_refusal.last_writer_reassigned(session, pattern)

    @staticmethod
    async def _make_author(session: AsyncSession, project: Project, pattern: RecurringPattern, actor: User) -> None:
        """Make *actor* the author and last writer of *pattern*, for its current person; audited.

        The caller checked *actor*'s author rights. Audited as
        ``recurring_pattern_taken_over`` with the previous author and the
        person recorded for them.
        """
        previous, previous_person = pattern.author_id, pattern.author_person_id
        pattern.author_id = actor.id
        pattern.author_person_id = acting_principal.account_person_id(actor)
        record_writer(pattern, actor)
        session.add(pattern)
        await session.flush()
        await SecurityAuditService().log_event(
            session,
            AuditEvent.RECURRING_PATTERN_TAKEN_OVER,
            user_id=actor.id,
            resource_type="recurring_pattern",
            resource_id=pattern.id,
            project_id=project.id,
            details={"previous_author_id": previous, "previous_author_person_id": previous_person},
        )
        logger.info(
            "Recurring pattern %d: author %d (for %s) handed over to %d (for %s)",
            pattern.id,
            previous,
            previous_person,
            actor.id,
            pattern.author_person_id,
        )

    async def _require_authorship(
        self, session: AsyncSession, project: Project, pattern: RecurringPattern, actor: User
    ) -> None:
        """What *actor* must hold to become *pattern*'s author (every caller of :meth:`_make_author`).

        The author's rights (:meth:`_require_author_rights`), the pattern's
        privacy (``issue_privacy.resolve``) and its template status
        (:meth:`_check_template_status`), each for an agent's person too.
        """
        await self._require_author_rights(session, project, actor)
        await issue_privacy.resolve(session, project, pattern.template_tracker_id, pattern.is_private, actor)
        await self._check_template_status(
            session, project.id, pattern.template_tracker_id, pattern.template_status_id, actor
        )

    @staticmethod
    async def _require_author_rights(session: AsyncSession, project: Project, author: User) -> None:
        """Refuse (403) a pattern author who may not add issues in *project*: generation would skip every run.

        The author's own ``add_issues`` (an administrator passes), and for an
        agent working for a person, the person's (``on_behalf_of_not_permitted``).
        """
        if not await check_permission(author, project.id, Permission.ADD_ISSUES, session):
            raise PermissionDeniedError(_("You may not add issues in this project, so you cannot author its series"))
        await agent_write_guard.require_in_project(session, author, Permission.ADD_ISSUES, project.id)

    async def delete(self, session: AsyncSession, pattern: RecurringPattern, actor: User) -> None:
        """Delete a pattern, as *actor* (the "on behalf of" guard, module docstring).

        Generated issues survive (``recurring_pattern_id`` is SET NULL on the
        issues FK); the pattern's RecurrenceExceptions cascade-delete.
        """
        await agent_write_guard.recurring_pattern_write(session, actor, pattern.project_id)
        await session.delete(pattern)
        await session.flush()

    # ------------------------------------------------------------------
    # Edit-scope methods
    # ------------------------------------------------------------------

    async def skip_occurrence(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        occurrence_at: datetime,
        actor: User,
    ) -> OccurrenceChange:
        """Mark a single occurrence as skipped (EXDATE), as *actor*.

        A skip is never generated and never counts as a completion. If an issue
        was already materialised for the occurrence and is *untouched* (still in
        its default/open status with done_ratio 0), it is deleted; otherwise the
        existing issue is left alone and only the skip is recorded.

        An issue *actor* may not see (the issue visibility rule; for an agent,
        its person's too: ``occurrence_issues``) is left alone too, and its id
        is not returned (:class:`OccurrenceChange`): the skip is still
        recorded. A kept issue *actor* may see is linked to the skip and its
        id returned.

        The deletion is *actor*'s (``IssueService.delete`` with the actor): the
        ``issue.deleted`` event names them, and for an agent working for a
        person that person must also hold ``delete_issues`` and see the issue
        (403 ``on_behalf_of_not_permitted``, nothing stored). The actor's own
        right to remove an untouched generated issue comes with
        ``manage_recurring_tasks``, as before.
        """
        await agent_write_guard.recurring_pattern_write(session, actor, pattern.project_id)
        exc = await self._upsert_exception(session, pattern, occurrence_at, kind="skip", payload=None)

        project = await self._resolve_project(session, pattern.project_id)
        existing = await occurrence_issue(session, pattern, project, occurrence_at, actor, Permission.DELETE_ISSUES)
        if existing is None:
            return OccurrenceChange(exc, None)
        if await self._is_untouched(session, existing):
            await self._issue_service.delete(session, existing, actor)
            exc.materialized_issue_id = None
        else:
            exc.materialized_issue_id = existing.id
        session.add(exc)
        await session.flush()
        return OccurrenceChange(exc, exc.materialized_issue_id)

    async def override_occurrence(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        occurrence_at: datetime,
        payload: OccurrenceOverride,
        actor: User,
    ) -> OccurrenceChange:
        """Override a single occurrence's field values (RECURRENCE-ID), as *actor*.

        The payload is shallow-merged over the template at generation time.
        Every field is checked for *actor* first (``recurring_override``: 422,
        nothing stored), the assignee by the assignee rule
        (``issue_assignees.check_assignee``). If the occurrence was already
        materialised and *actor* may see the issue, the payload is applied to
        it at once via :meth:`IssueService.update`, as *actor*, so the issue
        rules (and for an agent, its person's) are judged for the caller, and
        the history names them; its metadata is merged over the issue's. An
        issue *actor* (or an agent's person) may not see is left alone and its
        id is not returned (:class:`OccurrenceChange`); the override is still
        recorded.
        """
        await agent_write_guard.recurring_pattern_write(session, actor, pattern.project_id)
        project = await self._resolve_project(session, pattern.project_id)
        stored = await checked_override_payload(session, project, pattern, payload, actor)
        exc = await self._upsert_exception(session, pattern, occurrence_at, kind="override", payload=stored)
        # An override adds content the generator writes as the author: *actor* is the last writer, as for an update.
        record_writer(pattern, actor)
        session.add(pattern)

        existing = await occurrence_issue(session, pattern, project, occurrence_at, actor, Permission.EDIT_ISSUES)
        if existing is None:
            await session.flush()
            return OccurrenceChange(exc, None)
        await self._apply_override(session, existing, stored, actor)
        exc.materialized_issue_id = existing.id
        session.add(exc)
        await session.flush()
        return OccurrenceChange(exc, existing.id)

    async def _apply_override(self, session: AsyncSession, issue: Issue, stored: dict[str, Any], actor: User) -> None:
        """Apply a checked override to its generated *issue*, as *actor*; metadata merges over the issue's."""
        fields: dict[str, Any] = {
            key: stored[key] for key in ("subject", "description", "assigned_to_id", "priority_id") if key in stored
        }
        if "estimated_hours" in stored:
            fields["estimated_hours"] = Decimal(stored["estimated_hours"])
        if "metadata" in stored:
            fields["metadata"] = {**(issue.issue_metadata or {}), **stored["metadata"]}
        update = IssueUpdate(**fields, lock_version=issue.lock_version)
        await self._issue_service.update(session, issue, update, actor)

    async def split_from(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        occurrence_at: datetime,
        new_data: RecurringPatternCreate,
        actor: User,
    ) -> RecurringPattern:
        """Split a series at *occurrence_at* ("this-and-future").

        *actor*, who makes the split, is the new series' author (and last
        writer), held to an author's rights (:meth:`create`); the old series
        keeps its author and last writer: cutting it short adds nothing that
        needs a check.

        Creates a brand-new pattern (from *new_data*) anchored at the
        boundary, then terminates the old series just before it by setting
        ``pattern.until`` to one second before ``occurrence_at``. The new
        pattern carries the edited template/rule going forward; history on the
        old series is preserved untouched. Every check runs in :meth:`create`,
        before the old series is touched.
        """
        # The new series starts exactly at the boundary occurrence.
        new_data = new_data.model_copy(update={"dtstart": occurrence_at})
        project = await self._resolve_project(session, pattern.project_id)
        new_pattern = await self.create(session, project, new_data, actor)

        # Terminate the old series at the boundary. Use COUNT/UNTIL exclusivity:
        # clear any COUNT so UNTIL is valid, then set UNTIL just before the split.
        pattern.rrule_count = None
        pattern.until = occurrence_at - timedelta(seconds=1)
        session.add(pattern)
        await session.flush()
        return new_pattern

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _anchor_dtstart(dtstart: datetime, timezone: str) -> datetime:
        """Make a naive ``dtstart`` timezone-aware by anchoring it to ``timezone``.

        The web form and JSON API carry ``dtstart`` as a naive wall-clock value
        (an HTML ``datetime-local`` input has no offset) alongside a separate
        IANA ``timezone``. The recurrence engine requires a timezone-aware
        anchor, so a naive value is interpreted as local wall-clock in that
        timezone. Already-aware values denote an instant and pass through
        unchanged (e.g. MCP/API callers that send an explicit offset).
        """
        if dtstart.tzinfo is None:
            return dtstart.replace(tzinfo=ZoneInfo(timezone))
        return dtstart

    def _validate_rule(self, **spec_fields: Any) -> None:
        """Validate recurrence-rule coherence by expanding a tiny window.

        Builds a RecurrenceSpec from the given fields and expands one day; the
        engine raises ValueError on an incoherent spec, which we surface as a
        ValidationError.
        """
        try:
            spec = RecurrenceSpec(**spec_fields)
            start = spec_fields["dtstart"]
            expand_occurrences(spec, start, start + timedelta(days=_VALIDATION_WINDOW_DAYS))
        except ValueError as exc:
            raise ValidationError(message=f"Invalid recurrence rule: {exc}", field="recurrence")  # noqa: B904

    async def _filter_rotation(
        self,
        session: AsyncSession,
        project: Project,
        rotation: dict | None,
        actor: User,
    ) -> dict | None:
        """Filter ``assignee_rotation.user_ids`` to the people *actor* may assign the project's issues to.

        The DB-free rotation engine assumes ``user_ids`` is already vetted; the
        service drops everyone else (``issue_assignees.assignable_ids``: a
        direct, active member the actor may list, so not a user who reaches
        the project only through a group). Order is preserved, duplicates
        dropped. Returns the rotation dict with a filtered ``user_ids`` list,
        or the original value when there is nothing to filter.
        """
        if not rotation:
            return rotation
        user_ids = rotation.get("user_ids")
        if not user_ids:
            return rotation
        allowed = await assignable_ids(session, project, user_ids, actor)
        return {**rotation, "user_ids": [uid for uid in dict.fromkeys(user_ids) if uid in allowed]}

    async def _is_untouched(self, session: AsyncSession, issue: Issue) -> bool:
        """Simple heuristic: the issue is still in a default/open state.

        Treated as untouched when its status is not in a done/closed category
        and ``done_ratio`` is 0. (Comment/journal inspection is intentionally
        skipped for 0.2.0 — kept simple per spec.)
        """
        if issue.done_ratio != 0:
            return False
        status = await session.get(IssueStatus, issue.status_id)
        if status is not None and status.category in ("done", "closed"):  # noqa: SIM103
            return False
        return True

    async def _upsert_exception(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        occurrence_at: datetime,
        kind: str,
        payload: dict | None,
    ) -> RecurrenceException:
        """Insert or update the (pattern, occurrence) exception row."""
        result = await session.execute(
            select(RecurrenceException).where(
                RecurrenceException.recurring_pattern_id == pattern.id,
                RecurrenceException.occurrence_at == occurrence_at,
            )
        )
        exc = result.scalar_one_or_none()
        if exc is None:
            exc = RecurrenceException(
                recurring_pattern_id=pattern.id,
                occurrence_at=occurrence_at,
                kind=kind,
                override_payload=payload,
            )
            session.add(exc)
        else:
            exc.kind = kind
            exc.override_payload = payload
            # A person's own skip or override replaces one the generator recorded.
            exc.reason = None
            exc.missing_permission = None
            session.add(exc)
        await session.flush()
        return exc
