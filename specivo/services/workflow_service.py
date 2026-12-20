"""Workflow engine — transition tables, Redis cache, validation on status change and field rules."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import delete, exists, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.redis import CACHE_READ_ERRORS, REDIS_ERRORS, get_redis
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition
from specivo.schemas.issue import ISSUE_DATE_FIELDS, ISSUE_ESTIMATE_FIELDS
from specivo.schemas.workflow import FieldRuleCreate, TransitionCreate
from specivo.services.api_key_scope import admin_reaches
from specivo.services.issue_statuses import require_status
from specivo.services.permission_service import Permission

logger = logging.getLogger(__name__)

# Fields an update can clear by sending null; the others ignore a null.
_CLEARABLE_FIELDS = frozenset({"fixed_version_id", "sprint_id", *ISSUE_ESTIMATE_FIELDS, *ISSUE_DATE_FIELDS})

#: What a write does to an issue, for the field rules: ``edit`` judges the change of an existing issue
#: (an update, a move), ``create`` the first values of a new one, ``template`` only the status a recurring
#: pattern's issues are created in (their values are known per occurrence).
WriteKind = Literal["edit", "create", "template"]

#: The workflow refusals (422). An agent's person refused the same way gets 403 ``on_behalf_of_not_permitted``.
WORKFLOW_CODES = frozenset(
    {"workflow_transition_denied", "workflow_field_required", "workflow_field_readonly", "workflow_no_project_role"}
)


@dataclass(frozen=True, slots=True)
class WorkflowWrite:
    """One write of an issue, as the workflow judges it.

    *issue* is the issue as it stands; for a new issue, a transient stand-in
    in its tracker's default status with no field set
    (:meth:`WorkflowService.creation`). *data* is what the write requests: an
    ``IssueUpdate`` (see :func:`_requested_value`) or a mapping of field to
    the value the write stores (a move's cleared fields, a new issue's values).
    *target_status_id* is the status the issue ends up in.
    """

    issue: Issue
    data: Any
    target_status_id: int
    kind: WriteKind = "edit"

    @property
    def changes_status(self) -> bool:
        return self.target_status_id != self.issue.status_id


def _requested_value(update_data: Any, field_name: str) -> tuple[bool, Any]:
    """Return whether *update_data* sets *field_name*, and the value it would store.

    A mapping sets exactly its keys. An ``IssueUpdate`` follows
    ``IssueService.update_with_journal``: ``fixed_version_id``,
    ``sprint_id``, the estimates and the dates count as set when present in
    ``model_fields_set`` (null clears them); ``parent_id`` 0 means no parent; any other null means
    "leave unchanged".
    """
    if isinstance(update_data, Mapping):
        return field_name in update_data, update_data.get(field_name)
    value = getattr(update_data, field_name, None)
    if field_name in _CLEARABLE_FIELDS:
        return field_name in getattr(update_data, "model_fields_set", set()), value
    if field_name == "parent_id" and value == 0:
        return True, None
    return value is not None, value


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


@dataclass(frozen=True, slots=True)
class _FieldChange:
    """What a write does to one rule-governed field."""

    requested: bool
    new: Any
    current: Any
    #: The issue enters the rule's status with this write (a status change, a new issue).
    entering: bool

    @property
    def after(self) -> Any:
        return self.new if self.requested else self.current


def _edit_breaks_required(change: _FieldChange) -> bool:
    """Entering the status needs a value afterwards; staying in it refuses only clearing one."""
    if change.entering:
        return _is_empty(change.after)
    return change.requested and _is_empty(change.new) and not _is_empty(change.current)


#: Whether a write of kind ``WriteKind`` breaks a rule, by (kind, rule). A pair not listed never refuses:
#: a read-only rule protects a value an issue already has, so it binds a new issue's later edits, not its
#: first values; a recurring template is judged by its status only.
_RULE_BROKEN: dict[tuple[WriteKind, str], Callable[[_FieldChange], bool]] = {
    ("edit", "required"): _edit_breaks_required,
    ("edit", "readonly"): lambda change: change.requested and change.new != change.current,
    ("create", "required"): lambda change: _is_empty(change.after),
}


def _rule_error(rule: str, field_name: str) -> AppError:
    if rule == "required":
        return AppError(
            code="workflow_field_required",
            message=_("Field '{field}' is required for this status").format(field=field_name),
            status_code=422,
            field=field_name,
        )
    return AppError(
        code="workflow_field_readonly",
        message=_("Field '{field}' is read-only for this status").format(field=field_name),
        status_code=422,
        field=field_name,
    )


class WorkflowService:
    """Manages workflow transitions and field rules with Redis caching."""

    CACHE_PREFIX = "wf:trans"

    @property
    def cache_ttl(self) -> int:
        from specivo.core.config import get_settings

        return get_settings().workflow_cache_ttl

    # ------------------------------------------------------------------
    # Cache key helpers
    # ------------------------------------------------------------------

    def _cache_key(self, tracker_id: int, role_id: int, old_status_id: int) -> str:
        return f"{self.CACHE_PREFIX}:{tracker_id}:{role_id}:{old_status_id}"

    # ------------------------------------------------------------------
    # Core query methods
    # ------------------------------------------------------------------

    async def _get_allowed_for_role(
        self,
        session: AsyncSession,
        tracker_id: int,
        role_id: int,
        old_status_id: int,
    ) -> list[int]:
        """Get allowed new status IDs for a single role. Uses Redis cache."""
        cache_key = self._cache_key(tracker_id, role_id, old_status_id)

        try:
            redis = await get_redis()
            cached = await redis.get(cache_key)
            if cached is not None:
                return list(json.loads(cached))
        except CACHE_READ_ERRORS as exc:  # no or unreadable cache: read the database
            logger.debug("Workflow cache unavailable: %s", describe_error(exc))

        stmt = select(WorkflowTransition.new_status_id).where(
            WorkflowTransition.tracker_id == tracker_id,
            WorkflowTransition.role_id == role_id,
            WorkflowTransition.old_status_id == old_status_id,
        )
        result = await session.execute(stmt)
        allowed = [row[0] for row in result.all()]

        # Cache result
        try:
            redis = await get_redis()
            await redis.set(cache_key, json.dumps(allowed), ex=self.cache_ttl)
        except REDIS_ERRORS as exc:  # not cached: the next check reads the database again
            logger.debug("Workflow cache not written: %s", describe_error(exc))

        return allowed

    async def get_allowed_statuses(
        self,
        session: AsyncSession,
        tracker_id: int,
        role_ids: list[int],
        current_status_id: int,
    ) -> list[int]:
        """Union of allowed new statuses across all roles."""
        all_allowed: set[int] = set()
        for role_id in role_ids:
            allowed = await self._get_allowed_for_role(session, tracker_id, role_id, current_status_id)
            all_allowed.update(allowed)
        return sorted(all_allowed)

    async def allowed_status_ids(self, session: AsyncSession, user: User, issue: Issue) -> list[int]:
        """The statuses *user* may move *issue* to (``GET /issues/{ref}/allowed-statuses/``).

        An administrator (within the API key's project limit, ``admin_reaches``)
        and anyone while no workflow rule exists may pick any status; a user
        without a role in the project none. An agent working for a person may
        pick only what the person may pick too, as the update checks
        (``agent_write_guard.issue_workflow``): the intersection.
        """
        from specivo.services import acting_principal

        allowed = await self._allowed_for(session, user, issue)
        binding = await acting_principal.read_binding(session, user)
        if binding is None:
            return allowed
        if binding.person is None:
            return []
        person_allowed = set(await self._allowed_for(session, binding.person, issue))
        return [status_id for status_id in allowed if status_id in person_allowed]

    async def _allowed_for(self, session: AsyncSession, user: User, issue: Issue) -> list[int]:
        """:meth:`allowed_status_ids` for *user*'s own roles."""
        if self.bypasses(user, issue.project_id) or not await self._has_any_transitions(session):
            from specivo.models.lookups import IssueStatus

            return list((await session.execute(select(IssueStatus.id).order_by(IssueStatus.position))).scalars())
        role_ids = await self.role_ids(session, user, issue.project_id)
        if not role_ids:
            return []
        return await self.get_allowed_statuses(session, issue.tracker_id, role_ids, issue.status_id)

    async def _get_field_rules_for_role(
        self,
        session: AsyncSession,
        tracker_id: int,
        role_id: int,
        status_id: int,
    ) -> dict[str, str]:
        """Get field rules for a single role: {field_name: rule}."""
        stmt = select(WorkflowFieldRule).where(
            WorkflowFieldRule.tracker_id == tracker_id,
            WorkflowFieldRule.role_id == role_id,
            WorkflowFieldRule.status_id == status_id,
        )
        result = await session.execute(stmt)
        rules = result.scalars().all()
        return {r.field_name: r.rule for r in rules}

    async def get_field_rules(
        self,
        session: AsyncSession,
        tracker_id: int,
        role_ids: list[int],
        status_id: int,
    ) -> dict[str, str]:
        """Aggregate field rules across roles.

        - 'required': required if ANY role requires it.
        - 'readonly': readonly only if ALL roles mark it readonly.
        - 'required' overrides 'readonly' if conflict.
        """
        all_rules: list[dict[str, str]] = []
        for role_id in role_ids:
            rules = await self._get_field_rules_for_role(session, tracker_id, role_id, status_id)
            all_rules.append(rules)

        if not all_rules:
            return {}

        # Collect all field names mentioned
        all_fields: set[str] = set()
        for rules in all_rules:
            all_fields.update(rules.keys())

        merged: dict[str, str] = {}
        for field in all_fields:
            # Check if any role marks required
            is_required = any(r.get(field) == "required" for r in all_rules)
            if is_required:
                merged[field] = "required"
                continue

            # Check if ALL roles mark readonly
            is_readonly = all(r.get(field) == "readonly" for r in all_rules)
            if is_readonly:
                merged[field] = "readonly"

        return merged

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------
    #
    # Who is judged how, on every write path (create, update, bulk edit,
    # move, the scheduling cascade, commit commands):
    #
    # - an administrator whose bypass reaches the project (``admin_reaches``:
    #   within the API key's project limit, and for an administrator agent only
    #   while its person is one too) skips the transitions and the field rules;
    # - everyone else is judged by the roles ``permission_service.get_user_roles``
    #   resolves (memberships, else the Non member role on a public project),
    #   the same roles that grant ``edit_issues``;
    # - a user with no such role is refused once a rule applies (fails closed).
    #
    # An agent working for a person is judged again for the person
    # (``agent_write_guard.issue_workflow``).

    @staticmethod
    def bypasses(user: User, project_id: int) -> bool:
        """Whether *user* skips the workflow in *project_id*: an administrator whose bypass reaches it."""
        return admin_reaches(user, project_id)

    async def _has_any_transitions(self, session: AsyncSession) -> bool:
        """Check if the workflow_transitions table has any rows."""
        stmt = select(func.count()).select_from(WorkflowTransition)
        result = await session.execute(stmt)
        return (result.scalar() or 0) > 0

    async def role_ids(self, session: AsyncSession, user: User, project_id: int) -> list[int]:
        """The ids of the roles *user* holds in *project_id* (``permission_service.get_user_roles``).

        Memberships, the user's own and their groups'; without one, the Non
        member role on a public project. The transient anonymous role has no
        row, so no workflow rule can name it. None outside the API key's
        project limit.
        """
        from specivo.models.project import Project
        from specivo.services.permission_service import get_user_roles

        project = await session.get(Project, project_id)
        if project is None:
            return []
        return sorted({role.id for role in await get_user_roles(session, user, project) if role.id is not None})

    async def default_status_id(self, session: AsyncSession, tracker_id: int) -> int:
        """Return the tracker's default_status_id, or the first status by position: where a new issue starts."""
        from specivo.models.lookups import IssueStatus, Tracker

        tracker = await session.scalar(select(Tracker).where(Tracker.id == tracker_id))
        if tracker is None:
            raise NotFoundError(f"Tracker {tracker_id} not found")
        if tracker.default_status_id is not None:
            return tracker.default_status_id
        # Fall back to first status ordered by position
        status = await session.scalar(select(IssueStatus).order_by(IssueStatus.position).limit(1))
        if status is None:
            raise AppError(
                code="validation_error",
                message=_("No issue statuses found; run seed data first"),
                status_code=422,
            )
        return status.id

    async def initial_status(
        self,
        session: AsyncSession,
        project_id: int,
        tracker_id: int,
        status_id: int | None,
        values: Mapping[str, Any] | None,
        author: User,
        *,
        checked: bool = True,
        field: str = "status_id",
    ) -> int:
        """New issue's status: *status_id* (422 on *field* if unknown), else the tracker's default; judged if *checked*.

        The judgement (:meth:`creation`, :meth:`check_write`): a transition
        from the default status, and the required field rules of the status
        with *values* (the values as stored; None for a recurring template,
        judged by its status only); for an agent, its person too.
        """
        if status_id is not None:
            await require_status(session, status_id, field=field)
            if not checked:
                return status_id
        default_status_id = await self.default_status_id(session, tracker_id)
        if checked:
            write = self.creation(project_id, tracker_id, default_status_id, status_id, values)
            await self.check_write(session, write, author, Permission.ADD_ISSUES)
        return status_id if status_id is not None else default_status_id

    async def check_template_status(
        self, session: AsyncSession, project_id: int, tracker_id: int, status_id: int | None, actor: User
    ) -> None:
        """Refuse a recurring template status the workflow forbids *actor* to create an issue in.

        Judged as a new issue's status (:meth:`creation` with no values): a
        transition from the tracker's default status, for an agent's person
        too (403). None (the default) always passes. Field rules are not
        judged: a generated issue's values are known per occurrence, and the
        rules judge its later edits.
        """
        if status_id is not None:
            await self.initial_status(
                session, project_id, tracker_id, status_id, None, actor, field="template_status_id"
            )

    @staticmethod
    def creation(
        project_id: int,
        tracker_id: int,
        default_status_id: int,
        status_id: int | None,
        values: Mapping[str, Any] | None,
    ) -> WorkflowWrite:
        """The write of a new issue: a transition from the tracker's *default_status_id* to *status_id*.

        *status_id* None means the default. *values* are the new issue's
        values as they will be stored (the default priority resolved); None
        for a recurring pattern's template, judged by its status only.
        """
        stand_in = Issue(project_id=project_id, tracker_id=tracker_id, status_id=default_status_id)
        target = status_id if status_id is not None else default_status_id
        if values is None:
            return WorkflowWrite(issue=stand_in, data={}, target_status_id=target, kind="template")
        return WorkflowWrite(issue=stand_in, data=values, target_status_id=target, kind="create")

    @staticmethod
    def move(issue: Issue, new_assignee_id: int | None) -> WorkflowWrite:
        """The write of a move of *issue* to another project, judged where it is now.

        A move clears the version, the sprint and the category, and the
        assignee when they may not be assigned in the target project
        (*new_assignee_id*): an edit that clears them, so a read-only one
        with a value, or a required one emptied, refuses the move.
        """
        cleared = {"fixed_version_id": None, "sprint_id": None, "category_id": None, "assigned_to_id": new_assignee_id}
        return WorkflowWrite(issue, cleared, issue.status_id)

    async def check_write(
        self, session: AsyncSession, write: WorkflowWrite, actor: User, permission: Permission = Permission.EDIT_ISSUES
    ) -> None:
        """:meth:`check` for *actor*, then for the person an agent *actor* acts for.

        The person's refusal is 403 ``on_behalf_of_not_permitted``
        (``agent_write_guard.issue_workflow``; *permission* names the write
        in the audit row: ``add_issues`` for a new issue).
        """
        from specivo.services import agent_write_guard

        await self.check(session, write, actor)
        await agent_write_guard.issue_workflow(session, actor, write, permission)

    async def check(self, session: AsyncSession, write: WorkflowWrite, user: User) -> None:
        """Raise (422) when *user*'s workflow forbids *write*: its transition, then the field rules of its status."""
        if self.bypasses(user, write.issue.project_id):
            return
        if write.changes_status:
            await self._check_transition(session, write.issue, write.target_status_id, user)
        if write.kind != "template":  # a template is judged by its status only
            await self._check_field_rules(session, write, user)

    async def validate_transition(
        self,
        session: AsyncSession,
        issue: Issue,
        new_status_id: int,
        user: User,
    ) -> None:
        """Raise ValidationError if transition is not allowed.

        Admin users bypass (:meth:`bypasses`). If no workflow rules exist at
        all (empty table), allow any transition (backward compat).
        """
        if not self.bypasses(user, issue.project_id):
            await self._check_transition(session, issue, new_status_id, user)

    async def _check_transition(self, session: AsyncSession, issue: Issue, new_status_id: int, user: User) -> None:
        if not await self._has_any_transitions(session):
            return

        role_ids = await self.role_ids(session, user, issue.project_id)
        if not role_ids:
            # No roles in project — cannot determine allowed transitions
            raise AppError(
                code="workflow_transition_denied",
                message=_("No project roles found for user"),
                status_code=422,
                details={"allowed_status_ids": []},
            )

        allowed = await self.get_allowed_statuses(session, issue.tracker_id, role_ids, issue.status_id)

        if new_status_id not in allowed:
            raise AppError(
                code="workflow_transition_denied",
                message=_("Transition from status {old} to {new} is not allowed").format(
                    old=issue.status_id, new=new_status_id
                ),
                status_code=422,
                details={"allowed_status_ids": allowed},
            )

    async def _has_field_rules(self, session: AsyncSession, tracker_id: int) -> bool:
        """Whether any field rule exists for *tracker_id*: one small query."""
        stmt = select(exists().where(WorkflowFieldRule.tracker_id == tracker_id))
        return bool((await session.execute(stmt)).scalar())

    async def validate_field_rules(
        self,
        session: AsyncSession,
        issue: Issue,
        update_data: Any,
        user: User,
        target_status_id: int,
    ) -> None:
        """Raise if *update_data* breaks the field rules of the status the issue ends up in.

        Called on every update, with *target_status_id* the new status, or the
        current one when the status does not change. Judges what the request
        changes, so an old issue stays editable:

        - ``readonly``: refused only when the request sets the field to a value
          different from the current one (the edit form resends every field).
        - ``required``: on a status change, the value after the update must be
          present (an explicit null for a clearable field counts as empty).
          Without a status change, refused only when the request clears it.

        A new issue (:meth:`creation`) is judged by ``required`` only: each
        required field needs a value. An admin whose bypass reaches the
        project skips the rules. With no rule for the tracker, this costs one
        query.
        """
        if not self.bypasses(user, issue.project_id):
            await self._check_field_rules(session, WorkflowWrite(issue, update_data, target_status_id), user)

    async def _check_field_rules(self, session: AsyncSession, write: WorkflowWrite, user: User) -> None:
        rules = await self._governing_rules(session, write, user)
        for field_name, rule in sorted(rules.items()):
            broken = _RULE_BROKEN.get((write.kind, rule))
            if broken is not None and broken(self._field_change(write, field_name)):
                raise _rule_error(rule, field_name)

    async def _governing_rules(self, session: AsyncSession, write: WorkflowWrite, user: User) -> dict[str, str]:
        """The field rules *user*'s roles give the status *write* ends in: one query when the tracker has none.

        A tracker change in the same write keeps the current tracker's
        read-only rules too; a user with no role is refused (fails closed).
        """
        issue = write.issue
        _set, requested_tracker = _requested_value(write.data, "tracker_id")
        tracker_id = requested_tracker or issue.tracker_id
        leaving_tracker = issue.tracker_id if tracker_id != issue.tracker_id else None
        if not await self._has_field_rules(session, tracker_id) and not (
            leaving_tracker is not None and await self._has_field_rules(session, leaving_tracker)
        ):
            return {}

        role_ids = await self.role_ids(session, user, issue.project_id)
        if not role_ids:
            raise AppError(
                code="workflow_no_project_role",
                message=_("No project roles found for user"),
                status_code=422,
            )

        rules = dict(await self.get_field_rules(session, tracker_id, role_ids, write.target_status_id))
        if leaving_tracker is not None:
            # What the current tracker protects can't be escaped by changing the tracker in the same request.
            current = await self.get_field_rules(session, leaving_tracker, role_ids, write.target_status_id)
            rules.update({name: rule for name, rule in current.items() if rule == "readonly"})
        return rules

    @staticmethod
    def _field_change(write: WorkflowWrite, field_name: str) -> _FieldChange:
        requested, new_val = _requested_value(write.data, field_name)
        current_val = getattr(write.issue, field_name, None)
        if field_name == "estimated_hours":
            # Zero estimated hours reads as none, stored or sent.
            new_val, current_val = new_val or None, current_val or None
        entering = write.changes_status or write.kind != "edit"
        return _FieldChange(requested=requested, new=new_val, current=current_val, entering=entering)

    # ------------------------------------------------------------------
    # Cache invalidation
    # ------------------------------------------------------------------

    async def invalidate_cache(self, tracker_id: int | None = None) -> None:
        """Clear cached transitions. Called on admin CRUD."""
        try:
            redis = await get_redis()
            if tracker_id is not None:  # noqa: SIM108
                pattern = f"{self.CACHE_PREFIX}:{tracker_id}:*"
            else:
                pattern = f"{self.CACHE_PREFIX}:*"
            keys = []
            async for key in redis.scan_iter(match=pattern):
                keys.append(key)  # noqa: PERF401
            if keys:
                await redis.delete(*keys)
        except REDIS_ERRORS as exc:
            # The cached transitions stay until their TTL: a removed transition may be
            # allowed that long. Logged, so an operator sees why.
            logger.warning("Workflow cache not invalidated (entries expire on their own): %s", describe_error(exc))

    # ------------------------------------------------------------------
    # Admin CRUD — Transitions
    # ------------------------------------------------------------------

    async def list_transitions(
        self,
        session: AsyncSession,
        tracker_id: int | None = None,
        role_id: int | None = None,
    ) -> list[WorkflowTransition]:
        stmt = select(WorkflowTransition)
        if tracker_id is not None:
            stmt = stmt.where(WorkflowTransition.tracker_id == tracker_id)
        if role_id is not None:
            stmt = stmt.where(WorkflowTransition.role_id == role_id)
        stmt = stmt.order_by(WorkflowTransition.id)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def create_transition(self, session: AsyncSession, data: TransitionCreate) -> WorkflowTransition:
        transition = WorkflowTransition(
            tracker_id=data.tracker_id,
            role_id=data.role_id,
            old_status_id=data.old_status_id,
            new_status_id=data.new_status_id,
        )
        session.add(transition)
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            raise AppError(  # noqa: B904
                code="conflict",
                message=_("Duplicate workflow transition"),
                status_code=409,
            )
        await self.invalidate_cache(data.tracker_id)
        return transition

    async def delete_transition(self, session: AsyncSession, transition_id: int) -> None:
        stmt = select(WorkflowTransition).where(WorkflowTransition.id == transition_id)
        result = await session.execute(stmt)
        transition = result.scalar_one_or_none()
        if transition is None:
            from specivo.core.exceptions import NotFoundError

            raise NotFoundError(_("Workflow transition not found"))
        tracker_id = transition.tracker_id
        await session.delete(transition)
        await session.flush()
        await self.invalidate_cache(tracker_id)

    async def adds_transitions(
        self, session: AsyncSession, tracker_id: int, role_id: int, transitions: list[dict]
    ) -> bool:
        """Whether replacing tracker+role's transitions with *transitions* adds one it does not have."""
        stmt = select(WorkflowTransition.old_status_id, WorkflowTransition.new_status_id).where(
            WorkflowTransition.tracker_id == tracker_id, WorkflowTransition.role_id == role_id
        )
        current = {tuple(row) for row in (await session.execute(stmt)).all()}
        wanted = {(t.get("old_status_id"), t.get("new_status_id")) for t in transitions}
        return not wanted <= current

    async def _transitions_left_outside(
        self,
        session: AsyncSession,
        *,
        tracker_id: int | None = None,
        role_id: int | None = None,
        but: int | None = None,
    ) -> bool:
        """Whether a transition other than tracker+role's (or than transition *but*) exists."""
        stmt = select(WorkflowTransition.id)
        if but is not None:
            stmt = stmt.where(WorkflowTransition.id != but)
        if tracker_id is not None and role_id is not None:
            stmt = stmt.where(
                ~((WorkflowTransition.tracker_id == tracker_id) & (WorkflowTransition.role_id == role_id))
            )
        return (await session.scalar(stmt.limit(1))) is not None

    @staticmethod
    async def _lock_transitions(session: AsyncSession) -> None:
        """Hold off other transition writes until this transaction ends, so the "last one" answer stays true.

        Without it two deletes at once could each see the other's row and both
        pass, leaving the table empty. Workflow edits are rare admin writes.
        """
        await session.execute(text("LOCK TABLE workflow_transitions IN SHARE ROW EXCLUSIVE MODE"))

    async def bulk_empties_workflow(
        self, session: AsyncSession, tracker_id: int, role_id: int, transitions: list[dict]
    ) -> bool:
        """Whether the bulk replace leaves no transition at all, which lets everyone make every transition."""
        if transitions:
            return False
        await self._lock_transitions(session)
        return not await self._transitions_left_outside(session, tracker_id=tracker_id, role_id=role_id)

    async def delete_empties_workflow(self, session: AsyncSession, transition_id: int) -> bool:
        """Whether deleting *transition_id* removes the last transition, which lets everyone make every transition."""
        await self._lock_transitions(session)
        found = await session.scalar(select(WorkflowTransition.id).where(WorkflowTransition.id == transition_id))
        return found is not None and not await self._transitions_left_outside(session, but=transition_id)

    async def role_delete_empties_workflow(self, session: AsyncSession, role_id: int) -> bool:
        """Whether deleting role *role_id* (its transitions cascade) leaves no transition at all."""
        await self._lock_transitions(session)
        found = await session.scalar(
            select(WorkflowTransition.id).where(WorkflowTransition.role_id == role_id).limit(1)
        )
        if found is None:
            return False
        other = select(WorkflowTransition.id).where(WorkflowTransition.role_id != role_id).limit(1)
        return await session.scalar(other) is None

    async def field_rule_role_id(self, session: AsyncSession, rule_id: int) -> int:
        """The role a field rule applies to, else ``NotFoundError``."""
        role_id = await session.scalar(select(WorkflowFieldRule.role_id).where(WorkflowFieldRule.id == rule_id))
        if role_id is None:
            raise NotFoundError(_("Workflow field rule not found"))
        return role_id

    async def bulk_replace_transitions(
        self,
        session: AsyncSession,
        tracker_id: int,
        role_id: int,
        transitions: list[dict],
    ) -> list[WorkflowTransition]:
        """Delete all transitions for tracker+role, then create new ones."""
        await session.execute(
            delete(WorkflowTransition).where(
                WorkflowTransition.tracker_id == tracker_id,
                WorkflowTransition.role_id == role_id,
            )
        )
        new_transitions = []
        for t in transitions:
            wt = WorkflowTransition(
                tracker_id=tracker_id,
                role_id=role_id,
                old_status_id=t["old_status_id"],
                new_status_id=t["new_status_id"],
            )
            session.add(wt)
            new_transitions.append(wt)
        await session.flush()
        await self.invalidate_cache(tracker_id)
        return new_transitions

    # ------------------------------------------------------------------
    # Admin CRUD — Field Rules
    # ------------------------------------------------------------------

    async def list_field_rules(
        self,
        session: AsyncSession,
        tracker_id: int | None = None,
        role_id: int | None = None,
    ) -> list[WorkflowFieldRule]:
        stmt = select(WorkflowFieldRule)
        if tracker_id is not None:
            stmt = stmt.where(WorkflowFieldRule.tracker_id == tracker_id)
        if role_id is not None:
            stmt = stmt.where(WorkflowFieldRule.role_id == role_id)
        stmt = stmt.order_by(WorkflowFieldRule.id)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def create_field_rule(self, session: AsyncSession, data: FieldRuleCreate) -> WorkflowFieldRule:
        rule = WorkflowFieldRule(
            tracker_id=data.tracker_id,
            role_id=data.role_id,
            status_id=data.status_id,
            field_name=data.field_name,
            rule=data.rule,
        )
        session.add(rule)
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            raise AppError(  # noqa: B904
                code="conflict",
                message=_("Duplicate workflow field rule"),
                status_code=409,
            )
        return rule

    async def delete_field_rule(self, session: AsyncSession, rule_id: int) -> None:
        stmt = select(WorkflowFieldRule).where(WorkflowFieldRule.id == rule_id)
        result = await session.execute(stmt)
        rule = result.scalar_one_or_none()
        if rule is None:
            from specivo.core.exceptions import NotFoundError

            raise NotFoundError(_("Workflow field rule not found"))
        await session.delete(rule)
        await session.flush()
