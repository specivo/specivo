"""Recurring-task generation: turn a pattern's due occurrences into issues.

:class:`RecurringGenerator` drives issue generation through the existing
:class:`~specivo.services.issue_service.IssueService`, so generated issues are
first-class (sequence numbers, watchers, journal, search embeddings — all for
free, no duplicate logic). ``RecurringPatternService`` inherits it, and the
Celery beat poller (``specivo.tasks.recurring``) calls its ``materialize``.

Key design decisions (also documented inline where they bite):

Look-ahead window
    Generation never expands an infinite series. The window upper bound is
    ``now + creation_lead_time_days``. The lower bound depends on anchor mode
    (see :meth:`RecurringGenerator.materialize`).

Idempotency
    Each generated issue carries ``(recurring_pattern_id, original_occurrence_at)``.
    A partial unique index on the issues table makes a duplicate insert impossible;
    we additionally diff against already-materialised occurrences before inserting
    so a re-run is a cheap no-op rather than a caught IntegrityError.

Date offsets (start_date / due_date)
    Each occurrence is a UTC instant; issue start/due are calendar dates. We take
    the occurrence's **local date** (in the pattern timezone) as the anchor.

    - ``due_offset_days`` is None  -> due_date = the occurrence date itself
      (the most intuitive default: "the thing is due on its occurrence day").
    - ``due_offset_days`` is an int -> due_date = occurrence date + offset.
    - ``start_offset_days`` is None -> start_date is left unset (None).
    - ``start_offset_days`` is an int -> start_date = occurrence date + offset.

    Rationale: a due date is the natural meaning of a recurring task's
    occurrence, so we default it on; a start date is optional planning detail,
    so we leave it off unless an offset is configured.

Carry-over / reset
    A generated instance is always born *fresh*: ``done_ratio=0``,
    ``closed_on=None``, and a non-terminal status (template status or tracker
    default — never a closed status). ``carry_over`` toggles whether the template
    values for description / assignee / metadata / estimated_hours are applied
    (True, the default behaviour) or dropped to defaults (False). For 0.2.0 the
    template *is* the carry-over source, so these toggles govern template
    application; cross-instance relation/attachment cloning is OUT OF SCOPE
    (relations/attachments are treated as no-ops — see TODOs).

The author must still be allowed
    Before creating anything each run asks whether the pattern's author is
    active and holds ``add_issues`` in the project now (and, for a pattern
    whose privacy differs from its tracker's default, ``set_issues_private``),
    with the rules of
    ``acting_principal.account_holds``: an administrator passes without a
    membership (``account_holds_admin``: for an agent working for a person,
    only while that person is an active administrator), everyone else needs
    the permission through their roles. People, agents working for a person
    and autonomous agents alike. A deactivated or locked author, one removed
    from the project, and one whose roles lost ``add_issues`` are refused:
    nothing is created, and each due occurrence is recorded as skipped with
    ``author_inactive`` or ``author_not_permitted`` (naming the permission),
    audited once per run that skipped something
    (``recurring_author_refused``). The pattern stays as it is, so the series
    resumes when the author gets access back or a manager takes the series
    over (``RecurringPatternService.take_over``).

An agent's pattern acts for the agent's person
    Generation writes as the pattern's author. When the author is a service
    account, it runs under that account's principal
    (``acting_principal.as_account``), so for an agent working for a person
    the "on behalf of" guard of ``IssueService.create`` checks the person,
    and the history names them. Before creating anything the run asks whether
    the person may still add issues in the project and is active
    (``acting_principal.person_refusal``), and, for a pattern whose privacy
    differs from its tracker's default, still holds ``set_issues_private``
    (the save checked it; the person may have lost it since). The assignee is
    judged for the person too (``assignable_or_none``, and ``assignable_ids``
    for a rotation's roster, both under the principal).
    If not, no issue is created: each
    occurrence whose time has come is recorded as skipped with the refusal
    code as its ``reason`` and the permission the person lacks as its
    ``missing_permission`` (so a later return of access does not create the
    missed ones in a burst), later ones in the window are left for a later
    run, and the refusal is audited once per run that skipped something
    (``on_behalf_of_refused``, throttled). The pattern stays as it is, so the
    series resumes when the person gets access back. Patterns of people and of
    autonomous agents are generated as before.

Assignee rotation at generation
    A rotation roster is vetted when the pattern is saved, but a member can stop
    being assignable afterwards (deactivated, removed from the project, or no
    longer listable for the author or the author's person). Each occurrence goes
    to the next roster entry that is assignable *now*, by the same rule as every
    other assignee (``issue_assignees.assignable_ids`` for the author, under the
    acting principal). A skipped member loses that turn: the cursor moves past
    whoever got the occurrence (see ``recurrence.rotation.next_assignable``).
    When no roster entry is assignable the occurrence is created unassigned, the
    cursor stays put, and the generator logs a ``recurring_rotation_unassigned``
    warning with the pattern, project and occurrence as structured fields.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project
from specivo.models.recurrence_exception import (
    REASON_AUTHOR_INACTIVE,
    REASON_AUTHOR_NOT_PERMITTED,
    RecurrenceException,
)
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services import acting_principal, issue_privacy
from specivo.services.issue_assignees import assignable_ids, assignable_or_none
from specivo.services.issue_service import CreateChecks, IssueService
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.recurrence import expand_macros, expand_occurrences, next_assignable, rotation_user_ids
from specivo.services.recurring_occurrences import RecurringOccurrenceReader
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

#: The refusals that name a permission in ``RecurrenceException.missing_permission``.
_NOT_PERMITTED = frozenset({acting_principal.CODE_NOT_PERMITTED, REASON_AUTHOR_NOT_PERMITTED})
#: The refusals of the author itself (the others are of the person an agent works for).
_AUTHOR_REFUSALS = frozenset({REASON_AUTHOR_INACTIVE, REASON_AUTHOR_NOT_PERMITTED})

#: A generated issue takes the privacy and metadata its pattern was saved with;
#: its assignee was already filtered by ``assignable_or_none`` or, for a rotation, by
#: ``assignable_ids`` in ``_rotation_assignee`` (one check, not two).
#: For an agent's pattern the person's ``set_issues_private`` is asked before the
#: run (``_check_person``), and the "on behalf of" guard, which has no switch,
#: asks it again in ``issue_privacy.resolve``.
_GENERATED_CHECKS = CreateChecks(privacy_permission=False, metadata=False, assignee=False)


@dataclass
class _Run:
    """One ``materialize`` call of one pattern: what every step of it reads."""

    pattern: RecurringPattern
    project: Project
    author: User
    now: datetime
    horizon: datetime
    exdates: set[datetime]
    overrides: dict[datetime, RecurrenceException]
    locale: str
    #: Why the author, or the author's person, may not create this series' issues now (a refusal code), or None.
    refusal: str | None = None
    #: The permission lacking when :attr:`refusal` is set (named in the audit row).
    refused_permission: Permission = Permission.ADD_ISSUES
    #: The occurrences this run recorded as skipped because of :attr:`refusal`.
    skipped: list[datetime] = field(default_factory=list)
    #: The rotation members who may be assigned, asked once per run (it cannot change within one).
    roster_assignable: set[int] | None = None


class RecurringGenerator(RecurringOccurrenceReader):
    """Generate the due issues of recurring patterns."""

    def __init__(self) -> None:
        self._issue_service = IssueService()
        self._journal_service = JournalService()

    # ------------------------------------------------------------------
    # Materialisation — the heart of generation
    # ------------------------------------------------------------------

    async def materialize(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        now: datetime,
        *,
        locale: str = "en",
    ) -> list[Issue]:
        """Generate any due issues for *pattern* up to the look-ahead horizon.

        Returns the list of newly created issues (empty if nothing was due).

        Fixed mode generates every in-window occurrence that has no issue yet
        (so overdue occurrences stack / catch up). Flexible mode generates at
        most one issue per run: the next occurrence, and only once the previous
        instance is closed.

        ``locale`` is the workspace language used to localize ``{{month}}`` /
        ``{{weekday}}`` template macros on generated issues.

        A pattern whose author, or whose agent's person, may no longer add
        issues in the project creates nothing and records due occurrences as
        skipped (see the module docstring).
        """
        if now.tzinfo is None:
            raise ValidationError(message="now must be timezone-aware")

        project = await self._resolve_project(session, pattern.project_id)
        author = await self._resolve_author(session, pattern.author_id)
        # Load this pattern's exceptions once: EXDATEs (skip) and override map.
        exdates, overrides = await self._load_exceptions(session, pattern.id)
        run = _Run(
            pattern=pattern,
            project=project,
            author=author,
            now=now,
            horizon=now + timedelta(days=pattern.creation_lead_time_days),
            exdates=exdates,
            overrides=overrides,
            locale=locale,
        )

        with acting_principal.as_account(author) as principal:
            await self._check_author(session, run, principal)
            if pattern.anchor_mode == "fixed":
                created = await self._materialize_fixed(session, run)
            else:
                created = await self._materialize_flexible(session, run)
            if run.refusal is not None and run.skipped:
                await self._report_refusal(session, run, principal)

        await self._record_run(session, pattern, now, created)
        return created

    async def _check_author(
        self, session: AsyncSession, run: _Run, principal: acting_principal.ActingPrincipal | None
    ) -> None:
        """Set :attr:`_Run.refusal` when the author, or an agent author's person, may not create the series' issues.

        In this order, so the reason names the first cause: the author is not
        active; the person an agent works for is refused (:meth:`_check_person`);
        the author does not hold ``add_issues``, or ``set_issues_private`` for a
        pattern whose privacy differs from its tracker's default (an
        administrator holds both, by the rule of
        ``acting_principal.account_holds_admin``). Runs under the
        author's principal, so an administrator agent working for a person who
        is not an administrator is judged by its own roles.
        """
        author, project_id = run.author, run.project.id
        if author.status != "active" or author.is_system_principal:
            run.refusal = REASON_AUTHOR_INACTIVE
            return
        if principal is not None and principal.acts_for_someone_else:
            await self._check_person(session, run)
            if run.refusal is not None:
                return
        # Asked separately from ``check_permission``: it reads an agent's person afresh, so an administrator
        # agent counts as one only while its person is an active administrator, also for an autonomous run.
        if await acting_principal.account_holds_admin(session, author):
            return
        for permission in await self._author_permissions(session, run.pattern):
            if not await check_permission(author, project_id, permission, session):
                run.refused_permission = permission
                run.refusal = REASON_AUTHOR_NOT_PERMITTED
                return

    @staticmethod
    async def _author_permissions(session: AsyncSession, pattern: RecurringPattern) -> list[Permission]:
        """What the author must hold for *pattern*'s issues: ``add_issues``, and ``set_issues_private`` when needed.

        The privacy is needed when the pattern's differs from its tracker's
        default, read now (the tracker's default may have changed since the save).
        """
        if pattern.is_private == await issue_privacy.private_by_default(session, pattern.template_tracker_id):
            return [Permission.ADD_ISSUES]
        return [Permission.ADD_ISSUES, Permission.SET_ISSUES_PRIVATE]

    async def _check_person(self, session: AsyncSession, run: _Run) -> None:
        """Set :attr:`_Run.refusal` when the author's person may not create the series' issues now.

        The person must add issues in the project, and, when the pattern's
        privacy differs from its tracker's default, hold ``set_issues_private``
        there too (the check its save made, asked again: the person may have
        lost it since). Called only for an agent working for a person.
        """
        pattern, author, project_id = run.pattern, run.author, run.project.id
        run.refusal = await acting_principal.person_refusal(session, author, Permission.ADD_ISSUES, project_id)
        if run.refusal is not None or pattern.is_private == await issue_privacy.private_by_default(
            session, pattern.template_tracker_id
        ):
            return
        run.refused_permission = Permission.SET_ISSUES_PRIVATE
        run.refusal = await acting_principal.person_refusal(session, author, Permission.SET_ISSUES_PRIVATE, project_id)

    @staticmethod
    async def _record_run(
        session: AsyncSession, pattern: RecurringPattern, now: datetime, created: list[Issue]
    ) -> None:
        """Bookkeeping of a run (observability only — never used for dedupe)."""
        pattern.last_run_at = now
        max_occ = max((i.original_occurrence_at for i in created if i.original_occurrence_at is not None), default=None)
        if max_occ is not None and (
            pattern.last_generated_occurrence_at is None or max_occ > pattern.last_generated_occurrence_at
        ):
            pattern.last_generated_occurrence_at = max_occ
        session.add(pattern)
        await session.flush()

    async def _materialize_fixed(self, session: AsyncSession, run: _Run) -> list[Issue]:
        """Fixed-mode generation: fill in every missing in-window occurrence.

        Window lower bound = ``dtstart`` so a first run (or a run after a long
        gap) regenerates the whole overdue stack inside the horizon.
        """
        pattern = run.pattern
        occurrences = expand_occurrences(self.build_spec(pattern), pattern.dtstart, run.horizon, run.exdates)
        if not occurrences:
            return []

        # One round-trip: which of these occurrences already have an issue?
        existing = await self._existing_occurrences(session, pattern.id)

        created: list[Issue] = []
        for occ in occurrences:
            if occ in existing:
                continue
            created.extend(await self._produce(session, run, occ))
        return created

    async def _materialize_flexible(self, session: AsyncSession, run: _Run) -> list[Issue]:
        """Flexible-mode generation: at most one next occurrence per run.

        - No instance yet  -> generate the first occurrence (if within horizon).
        - Latest instance open (not done/closed) -> generate nothing.
        - Latest instance closed -> generate the NEXT occurrence after it.

        The "next" anchor depends on ``base_date_strategy``:

        - ``scheduled``  -> the next scheduled occurrence strictly after the
          latest instance's ``original_occurrence_at``.
        - ``completion`` -> the next scheduled occurrence strictly after the
          instance's ``closed_on`` (when the work actually finished). This lets
          a late completion push the whole series forward.
        """
        pattern = run.pattern
        latest = await self._latest_instance(session, pattern.id)

        if latest is None:
            # No instance yet: generate the first occurrence within the horizon.
            occurrences = expand_occurrences(self.build_spec(pattern), pattern.dtstart, run.horizon, run.exdates)
            return await self._produce_next(session, run, occurrences)

        # An instance exists — only advance once it is done/closed.
        status = await session.get(IssueStatus, latest.status_id)
        if status is None or status.category not in ("done", "closed"):
            return []

        if pattern.base_date_strategy == "completion" and latest.closed_on is not None:
            anchor = latest.closed_on
        else:
            # 'scheduled' strategy, or no closed_on recorded: anchor on the
            # latest instance's scheduled occurrence.
            anchor = latest.original_occurrence_at or latest.created_at

        # Expand from the anchor forward and take the first occurrence strictly
        # after it. We widen the window start a touch before the anchor so the
        # engine's inclusive lower bound never drops the boundary occurrence.
        spec = self.build_spec(pattern)
        candidates = [
            o for o in expand_occurrences(spec, anchor - timedelta(seconds=1), run.horizon, run.exdates) if o > anchor
        ]
        # Guard against a duplicate if the next occurrence somehow already exists.
        if candidates and candidates[0] in await self._existing_occurrences(session, pattern.id):
            return []
        return await self._produce_next(session, run, candidates)

    async def _produce_next(self, session: AsyncSession, run: _Run, candidates: list[datetime]) -> list[Issue]:
        """Flexible mode: the issue of the first of *candidates*.

        When the run is refused, every candidate whose time has come is
        skipped at once (one at a time would take one poll each, and a
        return of access would then still create the overdue ones).
        """
        if not candidates:
            return []
        if run.refusal is None:
            return await self._produce(session, run, candidates[0])
        for occurrence in candidates:
            if occurrence > run.now:
                break
            await self._record_refused_skip(session, run, occurrence)
        return []

    async def _produce(self, session: AsyncSession, run: _Run, occurrence: datetime) -> list[Issue]:
        """The issue of *occurrence* as a list, or none when the run is refused (the occurrence is skipped once due)."""
        if run.refusal is None:
            return [await self._generate_issue(session, run, occurrence)]
        if occurrence <= run.now:
            await self._record_refused_skip(session, run, occurrence)
        return []

    async def _record_refused_skip(self, session: AsyncSession, run: _Run, occurrence: datetime) -> None:
        """Record *occurrence* as skipped with the refusal code as its reason; an override there becomes the skip.

        A ``*_not_permitted`` skip also names the permission that was lacking.
        """
        exc = run.overrides.get(occurrence)
        if exc is None:
            exc = RecurrenceException(recurring_pattern_id=run.pattern.id, occurrence_at=occurrence)
        exc.kind = "skip"
        exc.override_payload = None
        exc.reason = run.refusal
        exc.missing_permission = run.refused_permission.value if run.refusal in _NOT_PERMITTED else None
        session.add(exc)
        await session.flush()
        run.skipped.append(occurrence)

    @staticmethod
    async def _report_refusal(
        session: AsyncSession, run: _Run, principal: acting_principal.ActingPrincipal | None
    ) -> None:
        """Log and audit a run that skipped occurrences because of :attr:`_Run.refusal`.

        The author's own refusal is audited as ``recurring_author_refused``,
        one row per run (a run skips only occurrences not skipped before);
        the person's as ``on_behalf_of_refused``, throttled.
        """
        code = run.refusal
        if code is None:
            return
        if code in _AUTHOR_REFUSALS:
            await RecurringGenerator._report_author_refusal(session, run, code)
            return
        if principal is None:  # a person's refusal comes only from ``_check_person``, run under an agent's principal
            raise RuntimeError(f"refusal {code} without an acting principal")
        logger.warning(
            "Recurring pattern %d: the person its agent works for lacks %s in project %d (%s); "
            "skipped %d occurrence(s)",
            run.pattern.id,
            run.refused_permission.value,
            run.project.id,
            code,
            len(run.skipped),
        )
        project_id, permission = run.project.id, run.refused_permission
        await acting_principal.audit_refusal(session, run.author, principal, permission, project_id, code)

    @staticmethod
    async def _report_author_refusal(session: AsyncSession, run: _Run, code: str) -> None:
        """Log and audit (``recurring_author_refused``) a run refused because of its author (*code*)."""
        logger.warning(
            "Recurring pattern %d: its author %d may not create issues in project %d (%s); skipped %d occurrence(s)",
            run.pattern.id,
            run.author.id,
            run.project.id,
            code,
            len(run.skipped),
        )
        await SecurityAuditService().log_event(
            session,
            AuditEvent.RECURRING_AUTHOR_REFUSED,
            user_id=run.author.id,
            resource_type="recurring_pattern",
            resource_id=run.pattern.id,
            project_id=run.project.id,
            permission=run.refused_permission.value if code == REASON_AUTHOR_NOT_PERMITTED else None,
            details={"reason": code, "skipped": len(run.skipped)},
        )

    # ------------------------------------------------------------------
    # Per-occurrence issue generation
    # ------------------------------------------------------------------

    async def _generate_issue(self, session: AsyncSession, run: _Run, occurrence: datetime) -> Issue:
        """Build one IssueCreate from the template and persist via IssueService."""
        pattern, project, author = run.pattern, run.project, run.author
        override = run.overrides.get(occurrence)
        carry = pattern.carry_over or {}

        # Carry-over toggles: when True (default for a configured group), apply
        # the template value; when explicitly False, fall back to the default.
        def carried(group: str) -> bool:
            # Default True: a freshly configured pattern with an empty carry_over
            # dict still applies its template values (the intuitive behaviour).
            return bool(carry.get(group, True))

        description = pattern.template_description if carried("description") else None
        estimated_hours: Decimal | None = pattern.template_estimated_hours if carried("estimated_hours") else None
        metadata: dict = dict(pattern.template_metadata) if carried("metadata") else {}

        # Reset checklist: if the template metadata carries checklist-style
        # boolean fields, reset them to False on the generated instance
        # (best-effort: any top-level bool key is treated as a checklist item).
        # TODO(0.3.0): subtask/checklist *cloning* (creating child issues from a
        # template checklist) is out of scope — only top-level bool reset here.
        if pattern.reset_checklist and metadata:
            metadata = {k: (False if isinstance(v, bool) else v) for k, v in metadata.items()}

        assigned_to_id = await self._resolve_assignee(session, run, occurrence, carry_assignee=carried("assignee"))

        subject = pattern.template_subject

        # Apply the per-occurrence override payload (shallow-merge over template).
        # NOTE: relations/attachments carry-over (carry_over["relations"] /
        # ["attachments"]) is intentionally a no-op for 0.2.0.
        # TODO(0.3.0): clone relations / copy attachment files when those
        # carry_over groups are enabled.
        if override is not None and override.override_payload:
            payload = override.override_payload
            if "subject" in payload:
                subject = payload["subject"]
            if "description" in payload:
                description = payload["description"]
            if "estimated_hours" in payload and payload["estimated_hours"] is not None:
                estimated_hours = Decimal(str(payload["estimated_hours"]))
            if "metadata" in payload and isinstance(payload["metadata"], dict):
                metadata = {**metadata, **payload["metadata"]}
            if "priority_id" in payload:
                pass  # handled below via override_priority

        # Expand {{date}} macros against this occurrence's local date, so each
        # generated issue is distinct (e.g. "{{month}} {{year}}" review).
        local_date = self._occurrence_local_date(pattern, occurrence)
        subject = expand_macros(subject, local_date, run.locale) or subject
        description = expand_macros(description, local_date, run.locale)

        start_date, due_date = self._compute_dates(pattern, occurrence)

        issue_create = IssueCreate(
            project_key=project.key,
            tracker_id=pattern.template_tracker_id,
            subject=subject,
            description=description,
            # status_id: never carry a closed status. Use the template status
            # when set, else let IssueService resolve the tracker default. Both
            # paths yield a non-terminal status for a brand-new instance.
            status_id=pattern.template_status_id,
            priority_id=self._override_priority(override) or pattern.template_priority_id,
            assigned_to_id=assigned_to_id,
            category_id=pattern.template_category_id,
            fixed_version_id=pattern.template_fixed_version_id,
            # By default generated issues are NOT pinned to a sprint (avoids
            # skewing velocity); template_sprint_id is stored but not applied.
            sprint_id=None,
            start_date=start_date,
            due_date=due_date,
            estimated_hours=estimated_hours,
            done_ratio=0,  # always reset
            is_private=pattern.is_private,
            metadata=metadata,
        )

        issue = await self._issue_service.create(
            session,
            project,
            issue_create,
            author,
            recurring_pattern_id=pattern.id,
            original_occurrence_at=occurrence,
            # The pattern's privacy was resolved, and authorised, when it was
            # saved, and so was its template metadata: a schema tightened since
            # then must not stop the series. Later edits are judged as usual.
            checks=_GENERATED_CHECKS,
        )

        # Record provenance in the activity log: "Created from recurring pattern".
        await self._journal_service.record_recurring_source(session, issue, author, pattern.id, pattern.name)

        # If this occurrence had an override exception row, link the new issue.
        if override is not None:
            override.materialized_issue_id = issue.id
            session.add(override)

        return issue

    async def _resolve_assignee(
        self, session: AsyncSession, run: _Run, occurrence: datetime, *, carry_assignee: bool
    ) -> int | None:
        """The assignee of *occurrence*: its override, else the rotation, else the template's default.

        The rotation advances on every generated occurrence, an overridden one
        included (the override replaces only that occurrence's assignee). A
        template or override assignee who may no longer be assigned leaves the
        occurrence unassigned; a rotation takes the next assignable member.
        """
        pattern = run.pattern
        override = run.overrides.get(occurrence)
        payload = override.override_payload if override is not None else None
        rotating = bool(rotation_user_ids(pattern.assignee_rotation))
        override_assignee = payload is not None and "assigned_to_id" in payload
        rotated = (
            await self._rotation_assignee(session, run, occurrence, used=not override_assignee) if rotating else None
        )
        if payload is not None and override_assignee:
            candidate = payload["assigned_to_id"]
        elif rotating:
            return rotated  # already checked by _rotation_assignee
        else:
            candidate = pattern.template_assigned_to_id if carry_assignee else None
        return await assignable_or_none(session, run.project, candidate, run.author)

    @staticmethod
    async def _rotation_assignee(session: AsyncSession, run: _Run, occurrence: datetime, *, used: bool) -> int | None:
        """The next assignable rotation member for *occurrence*, advancing the pattern's cursor.

        Who is assignable is asked once per run for the whole roster, for the
        author (under the acting principal, so for an agent its person counts
        too). When the pick is *used* (no override assignee replaces it),
        members passed over are logged, and an occurrence nobody can take is
        logged as a ``recurring_rotation_unassigned`` warning.
        """
        pattern, project = run.pattern, run.project
        if run.roster_assignable is None:
            roster = rotation_user_ids(pattern.assignee_rotation)
            run.roster_assignable = await assignable_ids(session, project, roster, run.author)
        pick = next_assignable(pattern.assignee_rotation, pattern.rotation_index, run.roster_assignable)
        pattern.rotation_index = pick.next_index
        if not used:
            return pick.user_id
        details = {
            "pattern_id": pattern.id,
            "project_id": project.id,
            "occurrence_at": occurrence.isoformat(),
            "passed_over_user_ids": list(pick.passed_over),
        }
        if pick.user_id is None:
            logger.warning(
                "Recurring pattern %d: no rotation member can be assigned issues in %s; occurrence %s left unassigned",
                pattern.id,
                project.key,
                details["occurrence_at"],
                extra={"event": "recurring_rotation_unassigned", **details},
            )
        elif pick.passed_over:
            logger.info(
                "Recurring pattern %d: passed over %d rotation member(s) who cannot be assigned issues in %s",
                pattern.id,
                len(pick.passed_over),
                project.key,
                extra={"event": "recurring_rotation_passed_over", "assigned_to_id": pick.user_id, **details},
            )
        return pick.user_id

    @staticmethod
    def _occurrence_local_date(pattern: RecurringPattern, occurrence: datetime) -> date:
        """Return *occurrence*'s calendar date as seen in the pattern timezone."""
        try:
            tz = ZoneInfo(pattern.timezone)
        except Exception:  # noqa: BLE001
            tz = ZoneInfo("UTC")
        return occurrence.astimezone(tz).date()

    def _compute_dates(self, pattern: RecurringPattern, occurrence: datetime) -> tuple[Any, Any]:
        """Derive (start_date, due_date) calendar dates from an occurrence.

        See the module docstring for the offset rules. The occurrence's *local*
        date (in the pattern timezone) is the anchor.
        """
        local_date = self._occurrence_local_date(pattern, occurrence)

        if pattern.due_offset_days is None:
            due_date = local_date
        else:
            due_date = local_date + timedelta(days=pattern.due_offset_days)

        if pattern.start_offset_days is None:
            start_date = None
        else:
            start_date = local_date + timedelta(days=pattern.start_offset_days)

        return start_date, due_date

    @staticmethod
    def _override_priority(override: RecurrenceException | None) -> int | None:
        """Extract a priority_id override from an exception payload, if any."""
        if override is not None and override.override_payload:
            value = override.override_payload.get("priority_id")
            if isinstance(value, int):
                return value
        return None

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    async def _latest_instance(self, session: AsyncSession, pattern_id: int) -> Issue | None:
        """Most-recently-scheduled materialised instance of a pattern."""
        result = await session.execute(
            select(Issue)
            .where(
                Issue.recurring_pattern_id == pattern_id,
                Issue.original_occurrence_at.is_not(None),
            )
            .order_by(Issue.original_occurrence_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _resolve_project(self, session: AsyncSession, project_id: int) -> Project:
        project = await session.get(Project, project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} not found")
        return project

    async def _resolve_author(self, session: AsyncSession, author_id: int) -> User:
        # Read afresh: the poller runs every pattern in one session, and a changed ``works_for_id`` must count.
        author = await session.get(User, author_id, populate_existing=True)
        if author is None:
            raise NotFoundError(f"User {author_id} not found")
        return author

    # ------------------------------------------------------------------
    # Generator entrypoint helpers (for the scheduler / Celery beat)
    # ------------------------------------------------------------------

    async def list_enabled(
        self,
        session: AsyncSession,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[RecurringPattern]:
        """Return enabled patterns ordered by id, optionally paginated.

        The Celery beat poller iterates this in fixed-size batches so a large
        number of patterns is never loaded into memory at once. The partial
        index ``ix_recurring_patterns_enabled WHERE enabled = true`` backs the
        filter. Ordering by ``id`` gives a stable, gap-free pagination cursor.
        Exceptions are eager-loaded so :meth:`materialize` does not issue an
        extra round-trip per pattern.
        """
        stmt = (
            select(RecurringPattern)
            .where(RecurringPattern.enabled.is_(True))
            .options(selectinload(RecurringPattern.exceptions))
            .order_by(RecurringPattern.id.asc())
            .offset(offset)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def list_due_patterns(self, session: AsyncSession) -> list[RecurringPattern]:
        """Return all enabled patterns (the scheduler iterates and materialises).

        Kept deliberately simple for 0.2.0: the look-ahead window inside
        :meth:`materialize` bounds the work, so the scheduler can call this and
        materialise each without further pre-filtering.
        """
        result = await session.execute(
            select(RecurringPattern)
            .where(RecurringPattern.enabled.is_(True))
            .options(selectinload(RecurringPattern.exceptions))
        )
        return list(result.scalars().all())

    async def run_due(self, session: AsyncSession, now: datetime | None = None) -> list[Issue]:
        """Materialise every enabled pattern. Returns all created issues."""
        when = now or utcnow()
        created: list[Issue] = []
        for pattern in await self.list_due_patterns(session):
            created.extend(await self.materialize(session, pattern, when))
        return created
