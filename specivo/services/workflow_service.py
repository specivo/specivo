"""Workflow engine — transition tables, Redis cache, validation on status change and field rules."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy import delete, exists, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.redis import CACHE_READ_ERRORS, REDIS_ERRORS, get_redis
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.user import User
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition
from specivo.schemas.workflow import FieldRuleCreate, TransitionCreate
from specivo.services.api_key_scope import admin_reaches
from specivo.services.issue_statuses import require_status
from specivo.services.permission_service import Permission
from specivo.services.workflow_write import WorkflowWrite as WorkflowWrite
from specivo.services.workflow_write import _requested_value as _requested_value
from specivo.services.workflow_write import check_field_changes

logger = logging.getLogger(__name__)

#: The workflow refusals (422). An agent's person refused the same way gets 403 ``on_behalf_of_not_permitted``.
WORKFLOW_CODES = frozenset(
    {"workflow_transition_denied", "workflow_field_required", "workflow_field_readonly", "workflow_no_project_role"}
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
        return bool(await session.scalar(select(exists().select_from(WorkflowTransition))))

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

    @staticmethod
    async def _tracker_default_status_id(session: AsyncSession, tracker_id: int) -> int | None:
        tracker = await session.get(Tracker, tracker_id)
        if tracker is None:
            raise NotFoundError(f"Tracker {tracker_id} not found")
        return tracker.default_status_id

    @staticmethod
    async def _first_status_id(session: AsyncSession) -> int:
        """Use the first status for a create with neither an explicit status nor a tracker default."""
        status = await session.scalar(select(IssueStatus.id).order_by(IssueStatus.position).limit(1))
        if status is None:
            raise AppError(
                code="validation_error",
                message=_("No issue statuses found; run seed data first"),
                status_code=422,
            )
        return status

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

        Check the transition from the default to the requested status, or check
        that the requested status starts a transition when no default is set.
        Check required fields with *values* (None for a recurring template).
        An agent's person must also pass these checks.
        """
        if status_id is not None:
            await require_status(session, status_id, field=field)
            if not checked:
                return status_id
        default_status_id = await self._tracker_default_status_id(session, tracker_id)
        if status_id is None:
            if default_status_id is None:
                default_status_id = await self._first_status_id(session)
            status_id = default_status_id
        if checked:
            write = self.creation(project_id, tracker_id, default_status_id, status_id, values)
            await self.check_write(session, write, author, Permission.ADD_ISSUES)
        return status_id

    async def check_template_status(
        self, session: AsyncSession, project_id: int, tracker_id: int, status_id: int | None, actor: User
    ) -> None:
        """Refuse a recurring template status the workflow forbids *actor* to create an issue in.

        Judged as a new issue's status (:meth:`creation` with no values): a
        transition from the tracker's default or an allowed starting status,
        for an agent's person too (403). None (the default) always passes. Field rules are not
        judged: a generated issue's values are known per occurrence, and the
        rules judge its later edits.
        """
        if status_id is not None:
            await require_status(session, status_id, field="template_status_id")
            write = await self.template_write(session, project_id, tracker_id, status_id)
            await self.check_write(session, write, actor, Permission.ADD_ISSUES)

    async def template_write(
        self, session: AsyncSession, project_id: int, tracker_id: int, status_id: int
    ) -> WorkflowWrite:
        """Judge a saved template's starting status without field rules."""
        default_status_id = await self._tracker_default_status_id(session, tracker_id)
        return self.creation(project_id, tracker_id, default_status_id, status_id, None)

    @staticmethod
    def creation(
        project_id: int,
        tracker_id: int,
        default_status_id: int | None,
        status_id: int,
        values: Mapping[str, Any] | None,
    ) -> WorkflowWrite:
        """Build a new issue's workflow write, with only a status check for templates."""
        original_status_id = status_id if default_status_id is None else default_status_id
        stand_in = Issue(project_id=project_id, tracker_id=tracker_id, status_id=original_status_id)
        return WorkflowWrite(
            issue=stand_in,
            data=values if values is not None else {},
            target_status_id=status_id,
            kind="template" if values is None else "create",
            checks_starting_status=default_status_id is None,
        )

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

        if write.changes_tracker and await session.get(Tracker, write.target_tracker_id) is None:
            raise ValidationError(_("Unknown tracker"), field="tracker_id")
        await self.check(session, write, actor)
        await agent_write_guard.issue_workflow(session, actor, write, permission)

    async def check(
        self, session: AsyncSession, write: WorkflowWrite, user: User, *, role_ids: list[int] | None = None
    ) -> None:
        """Raise (422) when *user*'s workflow forbids *write*: its transition, then the field rules of its status.

        *role_ids* judges with these roles instead of the ones *user* holds in
        the project: for a preview only, never for a write.
        """
        if self.bypasses(user, write.issue.project_id):
            return
        if write.requires_status_check:
            role_ids = await self._check_transition(session, write, user, role_ids)
        if write.kind != "template":  # a template is judged by its status only
            await self._check_field_rules(session, write, user, role_ids)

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
            await self._check_transition(session, WorkflowWrite(issue, {}, new_status_id), user)

    async def _check_transition(
        self, session: AsyncSession, write: WorkflowWrite, user: User, role_ids: list[int] | None = None
    ) -> list[int] | None:
        """Check the transition and return the roles used to judge it: *role_ids*, else those *user* holds."""
        if not await self._has_any_transitions(session):
            return role_ids
        if role_ids is None:
            role_ids = await self.role_ids(session, user, write.issue.project_id)
        allowed = await self._status_choices(session, write, role_ids) if role_ids else []
        if write.target_status_id not in allowed:
            raise AppError(
                code="workflow_transition_denied",
                message=await self._transition_denial(session, write, has_roles=bool(role_ids)),
                status_code=422,
                field="tracker_id" if write.changes_tracker else None,
                details={"allowed_status_ids": allowed},
            )
        return role_ids

    async def _status_choices(self, session: AsyncSession, write: WorkflowWrite, role_ids: list[int]) -> list[int]:
        tracker_id = write.target_tracker_id
        if not (write.checks_starting_status or write.retains_status_on_tracker_change):
            return await self.get_allowed_statuses(session, tracker_id, role_ids, write.issue.status_id)

        transition = WorkflowTransition
        scope = (transition.tracker_id == tracker_id, transition.role_id.in_(role_ids))
        if write.checks_starting_status:
            starts = select(transition.old_status_id).where(*scope).distinct().order_by(transition.old_status_id)
            return list(await session.scalars(starts))

        status_id = write.target_status_id
        uses_status = exists().where(
            *scope, or_(transition.old_status_id == status_id, transition.new_status_id == status_id)
        )
        return [status_id] if await session.scalar(select(uses_status)) else []

    @staticmethod
    async def _transition_denial(session: AsyncSession, write: WorkflowWrite, *, has_roles: bool) -> str:
        if not has_roles:
            return _("No project roles found for user")
        if write.changes_tracker or write.checks_starting_status:
            tracker = await session.get(Tracker, write.target_tracker_id)
            status = await session.get(IssueStatus, write.target_status_id)
            tracker_name = tracker.name if tracker is not None else write.target_tracker_id
            status_name = status.name if status is not None else write.target_status_id
            if write.checks_starting_status:
                return _("Status '{status}' is not an allowed starting status for tracker '{tracker}'.").format(
                    status=status_name, tracker=tracker_name
                )
            return _("Moving to tracker '{tracker}' in status '{status}' is not allowed by its workflow.").format(
                tracker=tracker_name, status=status_name
            )
        return _("Transition from status {old} to {new} is not allowed").format(
            old=write.issue.status_id, new=write.target_status_id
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

    async def _check_field_rules(
        self, session: AsyncSession, write: WorkflowWrite, user: User, role_ids: list[int] | None = None
    ) -> None:
        rules = await self._governing_rules(session, write, user, role_ids)
        check_field_changes(write, rules)

    async def _governing_rules(
        self, session: AsyncSession, write: WorkflowWrite, user: User, role_ids: list[int] | None
    ) -> list[tuple[str, str]]:
        """The field rules *user*'s roles give the status *write* ends in: one query when the tracker has none.

        A tracker change in the same write keeps the current tracker's
        read-only rules too; a user with no role is refused (fails closed).
        """
        issue = write.issue
        tracker_id = write.target_tracker_id
        leaving_tracker = issue.tracker_id if write.changes_tracker else None
        if not await self._has_field_rules(session, tracker_id) and not (
            leaving_tracker is not None and await self._has_field_rules(session, leaving_tracker)
        ):
            return []

        if role_ids is None:
            role_ids = await self.role_ids(session, user, issue.project_id)
        if not role_ids:
            raise AppError(
                code="workflow_no_project_role",
                message=_("No project roles found for user"),
                status_code=422,
            )

        rules = list((await self.get_field_rules(session, tracker_id, role_ids, write.target_status_id)).items())
        if leaving_tracker is not None:
            # What the current tracker protects can't be escaped by changing the tracker in the same request.
            current = await self.get_field_rules(session, leaving_tracker, role_ids, issue.status_id)
            rules.extend((name, rule) for name, rule in current.items() if rule == "readonly")
        return rules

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
