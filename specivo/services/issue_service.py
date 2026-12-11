"""Issue service — create, retrieve, and manage issues."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import Select, and_, case, delete, false, func, literal, or_, select, tuple_, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import AppError, ConflictError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.journal import Journal
from specivo.models.lookups import IssueCategory, IssuePriority, IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import PROJECT_STATUS_ACTIVE, Project, ProjectKeyAlias
from specivo.models.role import Role
from specivo.models.tag import TagLink
from specivo.models.time_entry import ActiveTimer, TimeEntry
from specivo.models.user import User
from specivo.models.version import Version
from specivo.schemas.issue import ISSUE_DATE_FIELDS, ISSUE_ESTIMATE_FIELDS, IssueCreate, IssueUpdate
from specivo.schemas.workflow import FIELD_RULE_FIELDS
from specivo.services import (
    acting_principal,
    agent_write_guard,
    domain_events,
    issue_ownership,
    issue_privacy,
    issue_read_rule,
)
from specivo.services.agent_work_session_service import AgentWorkSessionService
from specivo.services.api_key_scope import acts_as_admin, project_in_scope, scope_clause
from specivo.services.computed_metadata_service import load_project_settings, strip_computed
from specivo.services.issue_assignees import assignable_or_none, check_assignee
from specivo.services.issue_list_filters import NO_VALUE
from specivo.services.issue_priorities import require_priority
from specivo.services.journal_service import _JOURNALIZED_ATTRS, JournalService
from specivo.services.markdown_budget import check_markdown_length
from specivo.services.metadata_schema_service import MetadataSchemaService
from specivo.services.nested_set_service import NestedSetService
from specivo.services.watcher_service import WatcherService
from specivo.services.workflow_service import WorkflowWrite

logger = logging.getLogger(__name__)

# Largest value of an INTEGER column (issue ids and sequence numbers).
_MAX_INT4 = 2**31 - 1

# Max distinct issue refs resolved per render when validating autolinks. Bounds
# the DB lookup so text with a huge number of KEY-N tokens cannot turn one page
# view into an unbounded query. Refs beyond this cap render as plain text.
MAX_AUTOLINK_REFS = 500

# Allowed sort columns — prevents SQL injection via user-supplied sort params
_ALLOWED_SORT_FIELDS = frozenset(
    {
        "id",
        "subject",
        "status_id",
        "priority_id",
        "tracker_id",
        "assigned_to_id",
        "created_at",
        "updated_at",
        "due_date",
        "done_ratio",
    }
)


#: Plain fields an update sets when present (not ``None``), before the category and version ...
_UPDATE_LEADING_FIELDS: tuple[str, ...] = (
    "tracker_id",
    "status_id",
    "priority_id",
    "subject",
    "description",
    "assigned_to_id",
)
#: ... and after them, before the sprint and metadata.
_UPDATE_TRAILING_FIELDS: tuple[str, ...] = (
    "done_ratio",
    "is_private",
)


@dataclass(frozen=True, slots=True)
class CreateChecks:
    """The checks :meth:`IssueService.create` runs; all on unless a caller turns one off.

    - ``privacy_permission``: a privacy flag other than the tracker's default
      needs ``set_issues_private`` (off: the import keeps the source's flag,
      a recurring pattern's flag was authorised when it was saved);
    - ``text_length``: the description fits ``MAX_MARKDOWN_CHARS`` (off: the
      import keeps a longer one, then shown as plain text);
    - ``metadata``: metadata matches the project's schemas (off: the import
      keeps history and reports mismatches; a recurring template was
      validated when the pattern was saved);
    - ``assignee``: ``issue_assignees.check_assignee`` (off: the import keeps
      the source's historical assignee, a user it imported who may have left
      since).
    - ``priority_active``: a priority sent must be active (off: the import
      keeps the source's priority, a recurring template's was checked when it
      was saved). It must exist either way (``issue_priorities``).
    - ``module``: the project's issue tracking module is on, else 403 (off:
      the import loads a project's history whatever its modules; the
      recurring generator keeps its own rules).
    - ``workflow``: the workflow allows the new issue, as a transition from
      its tracker's default status to the status it is created in, with the
      required field rules of that status (``WorkflowService.creation``; off:
      the import keeps the source's status, a recurring pattern's template
      status was judged when the pattern was saved). While it is on, an
      agent's person is judged too.

    The "on behalf of" guard (``agent_write_guard``) has no switch: it acts
    only for an agent working for a person, which the import never is (it
    runs autonomous). With ``privacy_permission`` off it still asks an
    agent's person for ``set_issues_private``; the recurring generator asks
    that before its run, so a refusal skips occurrences instead of raising.
    """

    privacy_permission: bool = True
    text_length: bool = True
    metadata: bool = True
    assignee: bool = True
    date_order: bool = True
    priority_active: bool = True
    module: bool = True
    workflow: bool = True


ALL_CHECKS = CreateChecks()


def _set_present_fields(issue: Issue, data: IssueUpdate, names: tuple[str, ...]) -> None:
    """Copy each of *names* that *data* gives a value (not ``None``) onto *issue*."""
    for name in names:
        value = getattr(data, name)
        if value is not None:
            setattr(issue, name, value)


def _apply_dates(issue: Issue, data: IssueUpdate) -> None:
    """Copy the dates *data* sends onto *issue*; an explicit null clears one, an omitted one stays."""
    for name in ISSUE_DATE_FIELDS:
        if name in data.model_fields_set:
            setattr(issue, name, getattr(data, name))


def check_date_order(start: date | None, due: date | None) -> None:
    """Refuse a start date after the due date (422, the due date named)."""
    if start is not None and due is not None and start > due:
        raise ValidationError(_("The start date would be after the due date."), field="due_date")


def _check_create_input(data: IssueCreate, checks: CreateChecks) -> None:
    """The checks of a new issue's own values that *checks* keeps on: description length, date order."""
    if checks.text_length:
        check_markdown_length(data.description, "description")
    if checks.date_order:
        check_date_order(data.start_date, data.due_date)


def _dates_or_progress_sent(data: IssueUpdate) -> bool:
    """Whether *data* sets a value a parent derives from its children (dates, progress, estimated hours)."""
    return data.done_ratio is not None or bool({"estimated_hours", *ISSUE_DATE_FIELDS} & data.model_fields_set)


def _apply_estimates(issue: Issue, data: IssueUpdate) -> None:
    """Copy the estimates *data* sends onto *issue*; an explicit null clears one, an omitted one stays."""
    for name in ISSUE_ESTIMATE_FIELDS:
        if name in data.model_fields_set:
            value = getattr(data, name)
            if name == "estimated_hours" and not value and not issue.estimated_hours:
                # A zero estimated hours reads as none: clearing it changes nothing.
                continue
            setattr(issue, name, value)


#: The list filters that compare one issue column with a value; ``"none"``
#: (NO_VALUE) selects the issues without a value where the column may be empty
#: (see specivo.services.issue_list_filters).
_EQUALITY_FILTERS: tuple[tuple[str, Any, bool], ...] = (
    ("tracker_id", Issue.tracker_id, False),
    ("assigned_to_id", Issue.assigned_to_id, True),
    ("priority_id", Issue.priority_id, False),
    ("category_id", Issue.category_id, False),
    ("author_id", Issue.author_id, False),
    ("version_id", Issue.fixed_version_id, True),
    ("sprint_id", Issue.sprint_id, False),
)
#: Date bounds: (filter key, column, True for a lower bound).
_DATE_FILTERS: tuple[tuple[str, Any, bool], ...] = (
    ("created_after", Issue.created_at, True),
    ("created_before", Issue.created_at, False),
    ("updated_after", Issue.updated_at, True),
    ("updated_before", Issue.updated_at, False),
)


def _field_conditions(filters: dict) -> list[ColumnElement[bool]]:
    """WHERE conditions of the FK, tag, parent, subject and date filters, in that order."""
    conditions: list[ColumnElement[bool]] = []
    for key, column, nullable in _EQUALITY_FILTERS:
        value = filters.get(key)
        if nullable and value == NO_VALUE:
            conditions.append(column.is_(None))
        elif value is not None:
            conditions.append(column == value)
    if filters.get("tag_id") is not None:
        conditions.append(Issue.id.in_(select(TagLink.issue_id).where(TagLink.tag_id == filters["tag_id"])))
    if filters.get("parent_id") is not None:
        conditions.append(Issue.parent_id == filters["parent_id"])
    if filters.get("subject_contains"):
        escaped = filters["subject_contains"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(Issue.subject.ilike(f"%{escaped}%", escape="\\"))
    for key, column, lower in _DATE_FILTERS:
        if filters.get(key) is not None:
            conditions.append(column >= filters[key] if lower else column <= filters[key])
    return conditions


def _metadata_conditions(pairs: Iterable[tuple[str, Any]] | None) -> list[ColumnElement[bool]]:
    """One condition per metadata ``key=value`` pair (AND-combined by the caller).

    Each pair matches an issue when either:
      * issue_metadata->>'key' = value          (scalar equality)
      * issue_metadata->'key' @> '["value"]'    (array contains the value)
    so callers don't have to know whether the schema stores the key as a
    scalar string or as a list of strings.
    """
    conditions: list[ColumnElement[bool]] = []
    for key, value in pairs or ():
        value_str = str(value)
        # Build a JSONB array literal `[value]` via a parameterised
        # jsonb_build_array() so the value is properly escaped even when
        # it contains quotes, backslashes or unicode.
        array_literal = func.jsonb_build_array(value_str)
        conditions.append(
            or_(
                Issue.issue_metadata[key].astext == value_str,
                Issue.issue_metadata[key].op("@>")(array_literal),
            )
        )
    return conditions


def _issue_order_by(sort: str) -> list[Any]:
    """ORDER BY of ``field:direction`` pairs (``created_at:desc`` by default), unknown fields skipped.

    A unique last key: issues equal on the chosen sort (same priority, same
    status) keep one order, so pages neither skip nor repeat them.
    """
    order_clauses = []
    for raw in (sort or "created_at:desc").split(","):
        part = raw.strip()
        field, direction = part.rsplit(":", 1) if ":" in part else (part, "asc")
        field = field.strip().lower()
        col = getattr(Issue, field, None) if field in _ALLOWED_SORT_FIELDS else None
        if col is None:
            continue
        order_clauses.append(col.desc() if direction.strip().lower() == "desc" else col.asc())
    if not order_clauses:
        order_clauses = [Issue.created_at.desc()]
    order_clauses.append(Issue.id.asc())
    return order_clauses


@dataclass(slots=True)
class BoardLanes:
    """What :meth:`IssueService.board_lanes` returns: the cards of each lane's page and each lane's total."""

    #: Status id -> how many listed issues have that status.
    counts: dict[int, int]
    #: Status id -> the page shown, for lanes past page 1 (pages past the end moved back).
    pages: dict[int, int]
    per_lane: int
    #: Ids of every listed issue across all pages (only when asked for).
    ids: list[int] = field(default_factory=list)
    #: Status id -> the cards of the page shown, in the board's order.
    cards: dict[int, list[Issue]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def page_of(self, status_id: int) -> int:
        return self.pages.get(status_id, 1)


class IssueService:
    """Service layer for issue operations."""

    _nested_set = NestedSetService()
    _journal_service = JournalService()
    _watcher_service = WatcherService()
    _metadata_schema_service = MetadataSchemaService()
    _workflow_service: Any = None  # Lazy import to avoid circular dependency

    @property
    def workflow_service(self) -> Any:
        if self._workflow_service is None:
            from specivo.services.workflow_service import WorkflowService

            self._workflow_service = WorkflowService()
        return self._workflow_service

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _resolve_default_priority(self, session: AsyncSession) -> int:
        """Return the is_default=True priority, or the first active one."""
        result = await session.execute(
            select(IssuePriority).where(IssuePriority.is_default.is_(True), IssuePriority.active.is_(True)).limit(1)
        )
        priority = result.scalar_one_or_none()
        if priority is not None:
            return priority.id
        # Fall back to first active priority by position
        fallback = await session.execute(
            select(IssuePriority).where(IssuePriority.active.is_(True)).order_by(IssuePriority.position).limit(1)
        )
        priority = fallback.scalar_one_or_none()
        if priority is None:
            raise AppError(
                code="validation_error",
                message=_("No issue priorities found; run seed data first"),
                status_code=422,
            )
        return priority.id

    # ------------------------------------------------------------------
    # Version validation
    # ------------------------------------------------------------------

    async def _validate_fixed_version(self, session: AsyncSession, fixed_version_id: int, project_id: int) -> None:
        """Validate that fixed_version_id is a valid, open version in the project.

        Raises AppError (422) if the version does not exist, belongs to another
        project, or is locked/closed.
        """
        result = await session.execute(select(Version).where(Version.id == fixed_version_id))
        version = result.scalar_one_or_none()
        if version is None:
            raise AppError(
                code="validation_error",
                message=_("Version %(id)s not found") % {"id": fixed_version_id},
                status_code=422,
            )
        if version.project_id != project_id:
            raise AppError(
                code="validation_error",
                message=_("Version does not belong to this project"),
                status_code=422,
            )
        if version.status in ("locked", "closed"):
            raise AppError(
                code="validation_error",
                message=_("Cannot assign issues to a %(status)s version") % {"status": version.status},
                status_code=422,
            )

    async def _validate_category(self, session: AsyncSession, category_id: int, project_id: int) -> None:
        """Raise a 422 ``AppError`` unless *category_id* is a category of *project_id*.

        Another project's category is refused like a missing one, so the
        response does not reveal which ids exist elsewhere.
        """
        found = await session.scalar(
            select(IssueCategory.id).where(IssueCategory.id == category_id, IssueCategory.project_id == project_id)
        )
        if found is None:
            raise AppError(
                code="validation_error",
                message=_("Category %(id)s not found in this project") % {"id": category_id},
                status_code=422,
            )

    async def load_parent(self, session: AsyncSession, parent_id: int, project_id: int, user: User | None) -> Issue:
        """Return issue *parent_id* as a parent for an issue of *project_id*.

        The parent must be in the same project (subtasks never span projects,
        as moving an issue requires), within the API key's limit, and visible
        to *user* when one is given. Anything else is "not found", so the
        response does not reveal which issue ids exist.
        """
        parent = await session.scalar(select(Issue).where(Issue.id == parent_id))
        if (
            parent is None
            or parent.project_id != project_id
            or not project_in_scope(parent.project_id)
            or (user is not None and not await self._check_visible(session, parent, user))
        ):
            raise NotFoundError(f"Parent issue {parent_id} not found")
        return parent

    async def validate_sprint(self, session: AsyncSession, sprint_id: int, project_id: int) -> None:
        """Validate that issues of *project_id* may be put in sprint *sprint_id*.

        The sprint must exist, belong to the project and be active or planned:
        a completed sprint's membership never grows. Raises a 422 ``AppError``
        otherwise. Used by issue create and update, and by
        ``SprintService.complete_sprint`` for the sprint it moves issues to.
        """
        from specivo.models.sprint import Sprint

        result = await session.execute(select(Sprint).where(Sprint.id == sprint_id))
        sprint = result.scalar_one_or_none()
        if sprint is None:
            raise AppError(
                code="validation_error",
                message=_("Sprint %(id)s not found") % {"id": sprint_id},
                status_code=422,
            )
        if sprint.project_id != project_id:
            raise AppError(
                code="validation_error",
                message=_("Sprint does not belong to this project"),
                status_code=422,
            )
        if sprint.status == "completed":
            raise AppError(
                code="validation_error",
                message=_("Cannot assign issues to a completed sprint"),
                status_code=422,
            )

    # ------------------------------------------------------------------
    # Visibility helpers
    # ------------------------------------------------------------------

    async def _get_best_visibility(self, session: AsyncSession, user: User, project: Project) -> str | None:
        """Return the most permissive ``issues_visibility`` among *user*'s roles that grant ``view_issues``.

        Roles come from ``permission_service.get_user_roles``, so members,
        signed-in non-members and the anonymous user are resolved by the same
        rules as ``check_permission``. Returns None when no role grants
        ``view_issues``. Precedence: "all" > "default" > "own".
        """
        from specivo.services.permission_service import Permission, get_user_roles

        roles = await get_user_roles(session, user, project)
        return self._best_visibility(r.issues_visibility for r in roles if r.grants(Permission.VIEW_ISSUES))

    @staticmethod
    def _best_visibility(visibilities: Iterable[str]) -> str | None:
        """Return the most permissive of *visibilities*, or None when there are none.

        Precedence: "all" > "default" > "own".
        """
        seen = set(visibilities)
        if not seen:
            return None
        if "all" in seen:
            return "all"
        if "default" in seen:
            return "default"
        return "own"

    @staticmethod
    def _visibility_clause(user: User, visibility: str | None) -> ColumnElement[bool]:
        """Return the predicate selecting the issues *user* may see in a project at *visibility*.

        "all" / "default": non-private issues, plus private ones that are the
        user's own (:meth:`_own_clause`). "own": only the latter. None:
        nothing. The anonymous user owns nothing, so its "own" part is always
        false.

        Admins see everything; callers skip the filter for them.
        """
        own = IssueService._own_clause(user)
        if visibility in ("all", "default"):
            return or_(Issue.is_private.is_(False), own)
        if visibility == "own":
            return own
        return false()

    @staticmethod
    def _own_clause(user: User) -> ColumnElement[bool]:
        """The issues that are *user*'s own (``issue_ownership.own_clause``).

        Authored by them (an agent's authorship only for the person it works
        for now), assigned to them, or created for them by an agent. A person
        whose role shows only their own issues sees what their agent made for
        them, and the agent can keep working on it while it works for them.
        :meth:`_visible_at` is the same rule in Python and
        ``SearchService._issue_visible_sql`` in SQL.
        """
        return issue_ownership.own_clause(user)

    async def project_visible_issues_clause(
        self, session: AsyncSession, user: User, project: Project, *, bind: bool = True
    ) -> ColumnElement[bool] | None:
        """Return the predicate selecting the issues of *project* that *user* may see.

        The per-project form behind the project issue list: the best
        visibility among *user*'s roles there (``_get_best_visibility``)
        turned into ``_visibility_clause``. It does not restrict
        ``Issue.project_id`` itself; callers add that. Administrators are
        not filtered by roles. A project outside the authenticating API key's
        project limit shows nothing; so does a project whose issue tracking
        module is off, and an agent sees only what its person sees too
        (``issue_read_rule``). Never None.
        """
        if not project_in_scope(project.id):
            return false()

        async def by_roles(reader: User) -> ColumnElement[bool] | None:
            if acts_as_admin(reader):
                return None
            return self._visibility_clause(reader, await self._get_best_visibility(session, reader, project))

        return await issue_read_rule.narrowed_clause(session, user, by_roles, bind=bind)

    async def visible_issues_clause(
        self, session: AsyncSession, user: User, *, bind: bool = True
    ) -> ColumnElement[bool] | None:
        """Return a cross-project predicate selecting every issue *user* may see.

        The cross-project form of ``_get_best_visibility`` and
        ``_visibility_clause``, following ``permission_service.get_user_roles``:

        - a project the user holds a membership on: the best visibility among
          the membership roles that grant ``view_issues``. A membership whose
          roles grant none shows nothing and is not topped up by a fallback;
        - a public project without a membership: the Non member role's
          visibility, when it grants ``view_issues`` (never for the anonymous
          user);
        - a public, active project opted in to anonymous ``view_issues``,
          without a membership, while the instance switch is on: "default".

        Administrators are not filtered by roles. Everyone is narrowed to the
        authenticating API key's project limit
        (``specivo.services.api_key_scope``) and to the projects whose issue
        tracking module is on, and an agent to what its person sees too
        (``issue_read_rule``; *bind* False leaves the person out). Never None.
        """

        async def by_roles(reader: User) -> ColumnElement[bool] | None:
            clause = await self._visible_issues_clause(session, reader)
            limit = scope_clause(Issue.project_id)
            if limit is None:
                return clause
            return limit if clause is None else and_(clause, limit)

        return await issue_read_rule.narrowed_clause(session, user, by_roles, bind=bind)

    async def visible_by_roles_clause(self, session: AsyncSession, user: User) -> ColumnElement[bool] | None:
        """The issues *user*'s roles let them see, ignoring modules, key limits and binding (None: all)."""
        return await self._visible_issues_clause(session, user)

    async def _visible_issues_clause(self, session: AsyncSession, user: User) -> ColumnElement[bool] | None:
        """``visible_issues_clause`` before the API key project limit is applied.

        Built once per session and user (kept with the session's role cache,
        so ``clear_role_cache`` forgets it): a page that filters relations,
        issue references and agent sessions by it reads the memberships and
        the instance switch once.
        """
        if acts_as_admin(user):
            return None
        from specivo.services.permission_service import role_cache

        cache = role_cache(session)
        # works_for_id: an agent's own issues depend on the person it works for (issue_ownership).
        key = ("visible_issues", user.id, user.is_anonymous, user.works_for_id)
        if key not in cache:
            cache[key] = await self._build_visible_issues_clause(session, user)
        clause: ColumnElement[bool] = cache[key]
        return clause

    async def _build_visible_issues_clause(self, session: AsyncSession, user: User) -> ColumnElement[bool]:
        """The uncached body of ``_visible_issues_clause`` (never called for an admin)."""

        from specivo.services.anonymous_access_service import is_anonymous_access_enabled
        from specivo.services.permission_service import (
            Permission,
            get_non_member_role,
            user_memberships,
        )

        clauses: list[ColumnElement[bool]] = []
        member_project_ids: set[int] = set()

        if not user.is_anonymous:
            visibilities_by_project: dict[int, set[str]] = defaultdict(set)
            for project_id, roles in (await user_memberships(session, user)).items():
                member_project_ids.add(project_id)
                for role in roles:
                    if role.grants(Permission.VIEW_ISSUES):
                        visibilities_by_project[project_id].add(role.issues_visibility)

            projects_by_level: dict[str, list[int]] = defaultdict(list)
            for project_id, visibilities in visibilities_by_project.items():
                level = self._best_visibility(visibilities)
                if level is not None:
                    projects_by_level[level].append(project_id)
            clauses.extend(
                and_(Issue.project_id.in_(project_ids), self._visibility_clause(user, level))
                for level, project_ids in projects_by_level.items()
            )

            non_member = await get_non_member_role(session)
            if non_member is not None and non_member.grants(Permission.VIEW_ISSUES):
                public_projects = select(Project.id).where(Project.is_public.is_(True))
                if member_project_ids:
                    public_projects = public_projects.where(Project.id.not_in(sorted(member_project_ids)))
                clauses.append(
                    and_(
                        Issue.project_id.in_(public_projects),
                        self._visibility_clause(user, non_member.issues_visibility),
                    )
                )

        if await is_anonymous_access_enabled(session):
            opted_in = select(Project.id).where(
                Project.is_public.is_(True),
                Project.status == PROJECT_STATUS_ACTIVE,
                Project.anonymous_permissions.contains([Permission.VIEW_ISSUES.value]),
            )
            if member_project_ids:
                opted_in = opted_in.where(Project.id.not_in(sorted(member_project_ids)))
            clauses.append(and_(Issue.project_id.in_(opted_in), self._visibility_clause(user, "default")))

        return or_(*clauses) if clauses else false()

    async def is_visible(self, session: AsyncSession, issue: Issue, user: User) -> bool:
        """Return whether *user* may see an already loaded *issue* (the check behind ``get_by_id``)."""
        return await self._check_visible(session, issue, user)

    async def _check_visible(self, session: AsyncSession, issue: Issue, user: User) -> bool:
        """Return whether *user* may see *issue*. Callers raise ``NotFoundError`` when not.

        The roles decide (:meth:`_visible_by_roles`), with the module switch
        and an agent's person on top (``issue_read_rule``).
        """
        if not project_in_scope(issue.project_id):
            return False

        async def by_roles(reader: User) -> bool:
            return await self._visible_by_roles(session, issue, reader)

        return await issue_read_rule.sees_issue(session, issue, user, by_roles)

    async def _visible_by_roles(self, session: AsyncSession, issue: Issue, user: User) -> bool:
        """Whether *user*'s roles show *issue* (an administrator sees everything)."""
        if acts_as_admin(user):
            return True
        project = await session.get(Project, issue.project_id)
        if project is None:
            return False
        visibility = await self._get_best_visibility(session, user, project)
        return self._visible_at(issue, user, visibility)

    @staticmethod
    def _visible_at(issue: Issue, user: User, visibility: str | None) -> bool:
        """Return whether *user* sees the loaded *issue* at *visibility*: ``_visibility_clause`` in Python."""
        own = issue_ownership.owns_issue(user, issue)
        if visibility in ("all", "default"):
            return not issue.is_private or own
        if visibility == "own":
            return own
        return False

    async def users_who_can_view(self, session: AsyncSession, issue: Issue, user_ids: Iterable[int]) -> list[User]:
        """Return the users among *user_ids* who may see *issue*, in the order given.

        The batch form of ``is_visible`` for notification delivery, with the
        rules of ``visible_issues_clause``: the roles of the user's
        memberships, direct or through a group, and without one, on a public
        project, the Non member role and anonymous access. Administrators see
        everything, by the rule for stored accounts
        (``acting_principal.account_holds_admin_clause``): an administrator
        agent working for a person who is not an active administrator counts
        with its own roles only, whoever triggered the change. Only active,
        real accounts qualify, so locked and deactivated users get nothing.
        Every candidate is resolved at once, in a constant number of queries.

        The authenticating API key's project limit does not apply: it narrows
        what the caller reads, not who hears about the caller's changes.
        """
        ids = list(dict.fromkeys(user_ids))
        if not ids:
            return []
        users, visible = await self._resolve_viewers(session, [(issue, uid) for uid in ids])
        return [users[uid] for uid in ids if (issue.id, uid) in visible]

    async def visible_pairs(self, session: AsyncSession, pairs: Iterable[tuple[Issue, int]]) -> set[tuple[int, int]]:
        """``(issue id, user id)`` for the pairs of *pairs* whose user may see the issue.

        :meth:`users_who_can_view` over many issues at once (the e-mail
        sweeper's batch): the same rules, in a number of queries that grows
        with the public projects among the issues, not with the pairs.
        """
        _users, visible = await self._resolve_viewers(session, list(pairs))
        return visible

    @staticmethod
    async def _load_viewers(session: AsyncSession, user_ids: set[int]) -> tuple[dict[int, User], set[int]]:
        """The active, real users among *user_ids* by id, and the ids of those holding admin rights.

        Admin rights by the rule for stored accounts
        (``acting_principal.account_holds_admin_clause``), in the same query.
        """
        from specivo.services.anonymous_user_service import real_users_clause

        result = await session.execute(
            select(User, acting_principal.account_holds_admin_clause()).where(
                User.id.in_(user_ids), User.status == "active", real_users_clause()
            )
        )
        rows = result.all()
        return {user.id: user for user, _admin in rows}, {user.id for user, admin in rows if admin}

    async def _resolve_viewers(
        self, session: AsyncSession, pairs: list[tuple[Issue, int]]
    ) -> tuple[dict[int, User], set[tuple[int, int]]]:
        """The active, real users among *pairs* by id, and the ``(issue id, user id)`` pairs that are visible."""
        if not pairs:
            return {}, set()

        from specivo.models.user_group import UserGroupMember
        from specivo.services.permission_service import (
            Permission,
            anonymous_role,
            get_non_member_role,
            role_grants,
        )

        user_ids = {uid for _, uid in pairs}
        project_ids = {issue.project_id for issue, _ in pairs}
        users, admins = await self._load_viewers(session, user_ids)
        if not users:
            return {}, set()

        direct = select(
            Member.user_id.label("user_id"), Member.project_id.label("project_id"), Member.id.label("member_id")
        ).where(Member.project_id.in_(project_ids), Member.user_id.in_(users))
        via_group = (
            select(UserGroupMember.user_id, Member.project_id, Member.id)
            .join(Member, Member.group_id == UserGroupMember.group_id)
            .where(Member.project_id.in_(project_ids), UserGroupMember.user_id.in_(users))
        )
        principals = union_all(direct, via_group).subquery()
        rows = await session.execute(
            select(principals.c.user_id, principals.c.project_id, Role.issues_visibility, Role.permissions)
            .select_from(principals)
            .outerjoin(MemberRole, MemberRole.member_id == principals.c.member_id)
            .outerjoin(Role, Role.id == MemberRole.role_id)
        )
        # A membership whose roles grant no view_issues shows nothing and is
        # not topped up by the Non member role, as in get_user_roles.
        member_visibilities: dict[tuple[int, int], set[str]] = defaultdict(set)
        for user_id, project_id, visibility, permissions in rows:
            granted = member_visibilities[(user_id, project_id)]
            if visibility is not None and role_grants(permissions, Permission.VIEW_ISSUES):
                granted.add(visibility)

        projects = await session.execute(select(Project).where(Project.id.in_(project_ids)))
        non_member_visibilities: dict[int, set[str]] = {}
        non_member_role = None
        for project in projects.scalars().all():
            if not project.is_public:
                continue
            if non_member_role is None:
                non_member_role = await get_non_member_role(session)
            fallback = [non_member_role, await anonymous_role(session, project)]
            non_member_visibilities[project.id] = {
                role.issues_visibility for role in fallback if role is not None and role.grants(Permission.VIEW_ISSUES)
            }

        visible: set[tuple[int, int]] = set()
        for issue, user_id in pairs:
            user = users.get(user_id)
            if user is None:
                continue
            visibilities = member_visibilities.get(
                (user_id, issue.project_id), non_member_visibilities.get(issue.project_id, set())
            )
            if user_id in admins or self._visible_at(issue, user, self._best_visibility(visibilities)):
                visible.add((issue.id, user_id))
        return users, visible

    async def list_visible_children(self, session: AsyncSession, issue: Issue, user: User) -> list[Issue]:
        """Return *issue*'s direct children that *user* may see, in nested-set order."""
        stmt = (
            select(Issue)
            .where(Issue.parent_id == issue.id)
            .order_by(Issue.lft, Issue.id)
            .options(
                selectinload(Issue.tracker),
                selectinload(Issue.status),
                selectinload(Issue.priority),
                selectinload(Issue.category),
                selectinload(Issue.author),
                selectinload(Issue.assigned_to),
            )
        )
        visibility = await self.visible_issues_clause(session, user)
        if visibility is not None:
            stmt = stmt.where(visibility)
        return list((await session.execute(stmt)).scalars().all())

    # ------------------------------------------------------------------
    # Core operations
    # ------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        project: Project,
        data: IssueCreate,
        author: User,
        api_key_id: int | None = None,
        *,
        recurring_pattern_id: int | None = None,
        original_occurrence_at: datetime | None = None,
        checks: CreateChecks = ALL_CHECKS,
    ) -> Issue:
        """Create an issue with an atomic per-project sequence number.

        ``data.is_private`` None takes the tracker's ``private_by_default``;
        see ``issue_privacy.resolve``, which ``checks.privacy_permission`` is
        passed on to.

        Sequence assignment uses UPDATE … RETURNING so the increment and
        read are a single atomic database operation — no race condition
        is possible even under high concurrency.

        ``recurring_pattern_id`` / ``original_occurrence_at`` are set only by the
        recurring-pattern generator (RecurringPatternService.materialize). They
        are keyword-only and default to ``None`` so this purely additive change
        leaves every existing call site — and the public ``IssueCreate`` schema
        — untouched. Together they form the idempotency key for generated issues
        (a partial unique index on the issues table enforces one issue per
        ``(recurring_pattern_id, original_occurrence_at)``).

        *checks* (:class:`CreateChecks`) turns single checks off for callers
        that keep history or a template saved earlier; every other caller
        keeps the default, all on.
        """
        _check_create_input(data, checks)
        await issue_read_rule.require_module_to_create(session, project.id, checked=checks.module)
        await agent_write_guard.issue_create(session, author, project.id, data.parent_id)

        # Resolve optional fields to defaults before writing anything
        priority_id = data.priority_id
        if priority_id is None:
            priority_id = await self._resolve_default_priority(session)
        else:
            await require_priority(session, priority_id, active=checks.priority_active)
        values = {**data.model_dump(include=set(FIELD_RULE_FIELDS)), "priority_id": priority_id}
        status_id = await self.workflow_service.initial_status(
            session, project.id, data.tracker_id, data.status_id, values, author, checked=checks.workflow
        )

        is_private = await issue_privacy.resolve(
            session,
            project,
            data.tracker_id,
            data.is_private,
            author,
            check_permission_for_override=checks.privacy_permission,
        )

        await self._validate_create_refs(session, project, data, author, checks)

        # Strip project-derived (computed) metadata so it is never stored on the
        # issue — it is overlaid on read instead. This makes the field
        # un-settable from any client and impossible to drift.
        stored_metadata = strip_computed(data.metadata, project.settings)

        # Validate metadata against schemas (if any exist for this project/tracker)
        if checks.metadata:
            await self._metadata_schema_service.validate_metadata(session, project.id, data.tracker_id, stored_metadata)

        # Atomic sequence increment — guarantees no duplicate sequence_numbers
        # for this project under concurrent inserts.
        result = await session.execute(
            update(Project)
            .where(Project.id == project.id)
            .values(issue_sequence=Project.issue_sequence + 1)
            .returning(Project.issue_sequence, Project.key)
        )
        seq, key = result.one()

        # Resolve parent if provided
        parent: Issue | None = None
        if data.parent_id is not None:
            # Same project and key limit only: whether the caller may see the
            # parent is the entry point's check (imports and recurring tasks
            # create under parents their author need not see today).
            parent = await self.load_parent(session, data.parent_id, project.id, None)
            await self.check_parent(session, None, parent)

        issue = Issue(
            project_id=project.id,
            project_key=key,
            sequence_number=seq,
            tracker_id=data.tracker_id,
            status_id=status_id,
            priority_id=priority_id,
            category_id=data.category_id,
            fixed_version_id=data.fixed_version_id,
            sprint_id=data.sprint_id,
            author_id=author.id,
            assigned_to_id=data.assigned_to_id,
            # An agent working for a person creates the issue for them (own visibility counts it as theirs).
            on_behalf_of_id=acting_principal.person_acted_for(author.id),
            subject=data.subject,
            description=data.description,
            issue_metadata=stored_metadata,
            start_date=data.start_date,
            due_date=data.due_date,
            estimated_hours=data.estimated_hours,
            original_estimate=data.original_estimate,
            remaining_estimate=data.remaining_estimate,
            done_ratio=data.done_ratio,
            is_private=is_private,
            # Recurrence provenance — set only by the recurring-pattern generator.
            recurring_pattern_id=recurring_pattern_id,
            original_occurrence_at=original_occurrence_at,
        )
        session.add(issue)
        await session.flush()  # obtain issue.id

        # Initialize nested set position
        if parent is None:
            await self._nested_set.insert_root(session, issue)
        else:
            await self._nested_set.insert_child(session, parent, issue)
            # Recalculate parent's derived attributes
            await self._nested_set.recalculate_parent_attributes(session, parent)

        # Auto-watch: issue author always watches their own issue
        await self._watcher_service.auto_watch(session, issue, author)

        # Auto-watch: assigned user watches the issue (if assigned at creation)
        if data.assigned_to_id is not None and data.assigned_to_id != author.id:
            await self._watch_assignee(session, issue, data.assigned_to_id)

        # Store initial description as version 0 so the first edit has a diff baseline
        if issue.description:
            empty_attrs: dict[str, str | None] = {attr: None for attr, _ in _JOURNALIZED_ATTRS}
            initial_attrs: dict[str, str | None] = {attr: None for attr, _ in _JOURNALIZED_ATTRS}
            initial_attrs["description"] = issue.description
            await self._journal_service.record_change(
                session=session,
                issue=issue,
                user=author,
                old_attrs=empty_attrs,
                new_attrs=initial_attrs,
                notes=None,
                api_key_id=api_key_id,
            )

        logger.info(
            "Created issue %s (project=%s, tracker=%d, parent=%s)",
            issue.display_key,
            key,
            data.tracker_id,
            data.parent_id,
        )

        await domain_events.issue_created(session, issue, author)
        return issue

    async def _validate_create_refs(
        self, session: AsyncSession, project: Project, data: IssueCreate, author: User, checks: CreateChecks
    ) -> None:
        """The version, sprint and category belong to *project*; the assignee is one *author* may assign."""
        if data.fixed_version_id is not None:
            await self._validate_fixed_version(session, data.fixed_version_id, project.id)
        if data.sprint_id is not None:
            await self.validate_sprint(session, data.sprint_id, project.id)
        if data.category_id is not None:
            await self._validate_category(session, data.category_id, project.id)
        if data.assigned_to_id is not None and checks.assignee:
            await check_assignee(session, project, data.assigned_to_id, author)

    async def _watch_assignee(self, session: AsyncSession, issue: Issue, user_id: int) -> None:
        """Make the assignee *user_id* a watcher of *issue*."""
        assignee = await session.get(User, user_id)
        if assignee is not None:
            await self._watcher_service.auto_watch(session, issue, assignee)

    async def check_parent(self, session: AsyncSession, issue: Issue | None, parent: Issue) -> None:
        """Raise ``ValidationError`` (field ``parent_id``) when *parent* may not become *issue*'s parent.

        *issue* is None for an issue not created yet, which only the depth
        limit applies to; an existing issue may not become its own parent or
        the child of one of its descendants either.
        """
        if issue is not None:
            await self._nested_set.validate_parent(session, issue, parent)
            return
        await self._nested_set.check_depth(session, parent)

    async def get_by_display_key(self, session: AsyncSession, display_key: str, user: User) -> Issue:
        """Resolve a display key like 'ACME-42' to an Issue.

        Also accepts a bare numeric string (e.g. ``"42"``), which is treated
        as an internal ID lookup for backward compatibility.

        A visibility check is applied for *user*: invisible issues raise
        ``NotFoundError`` (404, not 403).

        Raises ``NotFoundError`` when no matching issue exists.
        """
        if "-" in display_key:
            # Project key format: ACME-42
            parts = display_key.rsplit("-", 1)
            if len(parts) == 2:
                try:
                    project_key = parts[0].upper()
                    seq = int(parts[1])
                except ValueError:
                    raise NotFoundError(f"Invalid issue reference: {display_key!r}")  # noqa: B904
                if not 0 < seq <= _MAX_INT4:
                    # Beyond the column's range the query itself would fail.
                    raise NotFoundError(f"Issue {display_key!r} not found")

                from sqlalchemy.orm import joinedload

                # The project comes along: the visibility check and the
                # caller's permission checks read it from the identity map,
                # which keeps it only while something refers to it.
                result = await session.execute(
                    select(Issue)
                    .where(Issue.project_key == project_key)
                    .where(Issue.sequence_number == seq)
                    .options(joinedload(Issue.project))
                )
                issue = result.scalar_one_or_none()
                if issue is None:
                    # Fall back to a retired reference (issue moved, project renamed).
                    aliased_id = await self._resolve_retired_ref(session, project_key, seq)
                    if aliased_id is not None:
                        try:
                            return await self.get_by_id(session, aliased_id, user=user)
                        except NotFoundError:
                            pass
                    raise NotFoundError(f"Issue {display_key!r} not found")
                if not await self._check_visible(session, issue, user):
                    raise NotFoundError(f"Issue {display_key!r} not found")
                return issue

        # Bare numeric ID fallback
        try:
            issue_id = int(display_key)
        except ValueError:
            raise NotFoundError(f"Invalid issue reference: {display_key!r}")  # noqa: B904
        return await self.get_by_id(session, issue_id, user=user)

    async def get_by_id(self, session: AsyncSession, issue_id: int, user: User | None = None) -> Issue:
        """Get an issue by its internal primary key.

        When ``user`` is provided, a visibility check is applied.
        Raises ``NotFoundError`` when the issue does not exist or is not visible.
        """
        if not 0 < issue_id <= _MAX_INT4:
            raise NotFoundError(f"Issue {issue_id} not found")
        result = await session.execute(select(Issue).where(Issue.id == issue_id))
        issue = result.scalar_one_or_none()
        if issue is None:
            raise NotFoundError(f"Issue {issue_id} not found")
        if not project_in_scope(issue.project_id) or (
            user is not None and not await self._check_visible(session, issue, user)
        ):
            raise NotFoundError(f"Issue {issue_id} not found")
        return issue

    async def get_with_relations(self, session: AsyncSession, issue_id: int, user: User | None = None) -> Issue:
        """Load an issue with all display relationships eagerly loaded.

        When ``user`` is provided, a visibility check is applied.
        Raises ``NotFoundError`` when the issue does not exist or is not visible.
        """
        from sqlalchemy.orm import joinedload

        result = await session.execute(
            select(Issue)
            .where(Issue.id == issue_id)
            .options(
                joinedload(Issue.tracker),
                joinedload(Issue.status),
                joinedload(Issue.priority),
                joinedload(Issue.category),
                joinedload(Issue.author),
                joinedload(Issue.assigned_to),
                joinedload(Issue.fixed_version),
                # The project (for the visibility check, which reads it with
                # ``session.get``) and the sprint come from the identity map
                # afterwards, so the issue page does not fetch them again.
                joinedload(Issue.project),
                joinedload(Issue.sprint),
            )
        )
        issue = result.scalar_one_or_none()
        if issue is None:
            raise NotFoundError(f"Issue {issue_id} not found")
        if not project_in_scope(issue.project_id) or (
            user is not None and not await self._check_visible(session, issue, user)
        ):
            raise NotFoundError(f"Issue {issue_id} not found")
        return issue

    async def get_by_display_key_with_relations(self, session: AsyncSession, display_key: str, user: User) -> Issue:
        """Resolve a display key or numeric ID, eager-loading all relations.

        A visibility check is applied for *user*.
        Raises ``NotFoundError`` when no matching issue exists or is not visible.
        """
        if "-" in display_key:
            parts = display_key.rsplit("-", 1)
            if len(parts) == 2:
                try:
                    project_key = parts[0].upper()
                    seq = int(parts[1])
                except ValueError:
                    raise NotFoundError(f"Invalid issue reference: {display_key!r}")  # noqa: B904
                if not 0 < seq <= _MAX_INT4:
                    # Beyond the column's range the query itself would fail.
                    raise NotFoundError(f"Issue {display_key!r} not found")

                from sqlalchemy.orm import joinedload

                # Use joinedload on 1:1 relations to fetch in a single SQL with
                # LEFT JOINs — one round trip instead of 7 for a single issue fetch.
                result = await session.execute(
                    select(Issue)
                    .where(Issue.project_key == project_key)
                    .where(Issue.sequence_number == seq)
                    .options(
                        joinedload(Issue.tracker),
                        joinedload(Issue.status),
                        joinedload(Issue.priority),
                        joinedload(Issue.category),
                        joinedload(Issue.author),
                        joinedload(Issue.assigned_to),
                        joinedload(Issue.fixed_version),
                        joinedload(Issue.project),
                        joinedload(Issue.sprint),
                    )
                )
                issue = result.scalar_one_or_none()
                if issue is None:
                    # Fall back to a retired reference (issue moved, project renamed).
                    aliased_id = await self._resolve_retired_ref(session, project_key, seq)
                    if aliased_id is not None:
                        try:
                            return await self.get_with_relations(session, aliased_id, user=user)
                        except NotFoundError:
                            pass
                    raise NotFoundError(f"Issue {display_key!r} not found")
                if not await self._check_visible(session, issue, user):
                    raise NotFoundError(f"Issue {display_key!r} not found")
                return issue

        try:
            issue_id = int(display_key)
        except ValueError:
            raise NotFoundError(f"Invalid issue reference: {display_key!r}")  # noqa: B904
        return await self.get_with_relations(session, issue_id, user=user)

    async def _resolve_retired_ref(self, session: AsyncSession, project_key: str, seq: int) -> int | None:
        """Return the issue id a retired ``KEY-N`` reference points to, if any.

        Called only when no current issue is ``KEY-N``. A reference retires in
        two ways: the issue moved to another project (``issue_ref_aliases``
        records its old key), or its project was renamed
        (``project_key_aliases`` records the old project key). The two
        combine: under a renamed project's old key, number ``N`` names the
        issue that has it in that project now or, when that issue moved out
        later, the issue that left under any key the project has had. Numbers
        are never reused within a project, so the answer is unique.

        No visibility check here; the caller applies it to the issue found.
        """
        issue_id: int | None = await session.scalar(
            select(IssueRefAlias.issue_id).where(
                IssueRefAlias.old_project_key == project_key,
                IssueRefAlias.old_sequence_number == seq,
            )
        )
        if issue_id is not None:
            return issue_id
        project_id = await session.scalar(
            select(ProjectKeyAlias.project_id).where(ProjectKeyAlias.old_key == project_key)
        )
        if project_id is None:
            return None
        issue_id = await session.scalar(
            select(Issue.id).where(Issue.project_id == project_id, Issue.sequence_number == seq)
        )
        if issue_id is not None:
            return issue_id
        project_keys = union_all(
            select(Project.key).where(Project.id == project_id),
            select(ProjectKeyAlias.old_key).where(ProjectKeyAlias.project_id == project_id),
        )
        return await session.scalar(
            select(IssueRefAlias.issue_id).where(
                IssueRefAlias.old_project_key.in_(project_keys),
                IssueRefAlias.old_sequence_number == seq,
            )
        )

    @staticmethod
    def _autolink_ref_pairs(texts: tuple[str | None, ...], limit: int = MAX_AUTOLINK_REFS) -> list[tuple[str, int]]:
        """Extract ``(project_key, sequence_number)`` pairs from *texts*, capped.

        Deduplicates and sorts the candidate refs for a deterministic result,
        then returns at most *limit* pairs. The cap bounds the database lookup
        in :meth:`resolve_known_issue_refs` so user-controlled text with a huge
        number of distinct ``KEY-N`` tokens cannot amplify a single page render
        into an unbounded query (stored DoS on the issue/wiki read path).
        """
        from specivo.services.markdown_service import find_issue_ref_candidates

        candidates: set[str] = set()
        for text in texts:
            candidates |= find_issue_ref_candidates(text)

        pairs: list[tuple[str, int]] = []
        for ref in sorted(candidates):
            key, _, num = ref.rpartition("-")
            try:
                pairs.append((key, int(num)))
            except ValueError:
                continue
            if len(pairs) >= limit:
                break
        return pairs

    async def resolve_known_issue_refs(self, session: AsyncSession, user: User, *texts: str | None) -> set[str]:
        """Return the subset of ``KEY-123`` refs in *texts* that resolve to an issue *user* may see.

        A reference is "known" when it matches a current issue
        ``(project_key, sequence_number)``, a previous reference recorded in
        ``issue_ref_aliases`` (i.e. the issue was moved) or the same number
        under a project's old key (``project_key_aliases``), and that issue is
        visible to *user* by the same rules as the issue list
        (``visible_issues_clause``: private issues, other projects, the
        anonymous rules and the API key project limit included). Used to
        validate autolinks before rendering, so a ref the reader cannot see
        renders exactly like one that does not exist: linking it would tell
        the reader the issue exists.

        The number of refs resolved per call is capped (``MAX_AUTOLINK_REFS``)
        to keep the lookup bounded regardless of input size; refs beyond the cap
        simply render as plain text.
        """
        pairs = self._autolink_ref_pairs(texts)
        if not pairs:
            return set()

        visibility = await self.visible_issues_clause(session, user)

        known: set[str] = set()
        current = select(Issue.project_key, Issue.sequence_number).where(
            tuple_(Issue.project_key, Issue.sequence_number).in_(pairs)
        )
        if visibility is not None:
            current = current.where(visibility)
        for key, num in await session.execute(current):
            known.add(f"{key}-{num}")

        # Only the refs no current issue answers can be retired ones.
        remaining = [(key, num) for key, num in pairs if f"{key}-{num}" not in known]
        if remaining:
            aliases = select(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).where(
                tuple_(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).in_(remaining)
            )
            if visibility is not None:
                aliases = aliases.join(Issue, Issue.id == IssueRefAlias.issue_id).where(visibility)
            for key, num in await session.execute(aliases):
                known.add(f"{key}-{num}")

        remaining = [(key, num) for key, num in remaining if f"{key}-{num}" not in known]
        if remaining:
            renamed = (
                select(ProjectKeyAlias.old_key, Issue.sequence_number)
                .join(Issue, Issue.project_id == ProjectKeyAlias.project_id)
                .where(tuple_(ProjectKeyAlias.old_key, Issue.sequence_number).in_(remaining))
            )
            if visibility is not None:
                renamed = renamed.where(visibility)
            for key, num in await session.execute(renamed):
                known.add(f"{key}-{num}")

        return known

    async def update(
        self,
        session: AsyncSession,
        issue: Issue,
        data: IssueUpdate,
        user: User,
        notes: str | None = None,
        api_key_id: int | None = None,
    ) -> Issue:
        """Apply a partial update to an issue; see :meth:`update_with_journal`."""
        updated, _journal = await self.update_with_journal(session, issue, data, user, notes, api_key_id)
        return updated

    async def update_with_journal(
        self,
        session: AsyncSession,
        issue: Issue,
        data: IssueUpdate,
        user: User,
        notes: str | None = None,
        api_key_id: int | None = None,
    ) -> tuple[Issue, Journal | None]:
        """Apply a partial update to an issue with optimistic locking.

        Returns the issue and the history entry the update created, or None
        when it changed nothing and carried no notes.

        ``data.lock_version`` must match the current ``issue.lock_version``
        in the database; otherwise ``ConflictError`` (409) is raised with the
        current version in ``details`` so the client can retry.

        Only fields that are not ``None`` in ``data`` are applied, except
        ``fixed_version_id``, ``sprint_id``, the three estimates
        (``ISSUE_ESTIMATE_FIELDS``) and the two dates (``ISSUE_DATE_FIELDS``):
        an explicit null clears those.

        A journal entry is created for every call that changes at least one
        journalized attribute or provides ``notes``.  The journal records
        field-level diffs (full text for description) and attributes the change
        to ``user`` / ``api_key_id``.
        """
        check_markdown_length(data.description, "description")
        check_markdown_length(notes, "notes")
        await agent_write_guard.issue_update(session, user, issue, data.parent_id)
        await self._check_update_allowed(session, issue, data, user)

        # Snapshot current values BEFORE applying changes
        old_attrs: dict = {attr: getattr(issue, attr) for attr, _ in _JOURNALIZED_ATTRS}
        before = domain_events.IssueSnapshot.of(issue)

        # The fields are applied in this order, each validation right before
        # its field, as the queries they run flush what came before.
        _set_present_fields(issue, data, _UPDATE_LEADING_FIELDS)
        await self._apply_category_and_version(session, issue, data)
        _apply_dates(issue, data)
        if set(ISSUE_DATE_FIELDS) & data.model_fields_set:
            check_date_order(issue.start_date, issue.due_date)
        _set_present_fields(issue, data, _UPDATE_TRAILING_FIELDS)
        _apply_estimates(issue, data)
        await self._apply_sprint(session, issue, data)
        await self._apply_metadata(session, issue, data)
        await self._apply_hierarchy(session, issue, data, user)

        await session.flush()

        # Snapshot new values AFTER applying changes
        new_attrs: dict = {attr: getattr(issue, attr) for attr, _ in _JOURNALIZED_ATTRS}

        # Record journal entry (returns None when nothing changed and no notes)
        journal, changes = await self._journal_service.record_change_with_details(
            session=session,
            issue=issue,
            user=user,
            old_attrs=old_attrs,
            new_attrs=new_attrs,
            notes=notes,
            api_key_id=api_key_id,
        )

        # Auto-watch: if assignee changed, add the new assignee as watcher
        if data.assigned_to_id is not None and data.assigned_to_id != before.assigned_to_id:
            await self._watch_assignee(session, issue, data.assigned_to_id)

        if journal is not None:
            await domain_events.issue_updated(session, issue, journal, user, before, changes)

        logger.info(
            "Updated issue %s by user %d",
            issue.display_key,
            user.id,
        )
        return issue, journal

    async def clear_assignee(self, session: AsyncSession, issue: Issue, user: User) -> Journal | None:
        """Leave *issue* unassigned as *user* (an administrator's clean-up), recorded in its history like an edit.

        :meth:`update` cannot clear the assignee (a null there means "unchanged").
        """
        old_attrs: dict = {attr: getattr(issue, attr) for attr, _ in _JOURNALIZED_ATTRS}
        before = domain_events.IssueSnapshot.of(issue)
        issue.assigned_to_id = None
        await session.flush()
        new_attrs: dict = {attr: getattr(issue, attr) for attr, _ in _JOURNALIZED_ATTRS}
        journal, changes = await self._journal_service.record_change_with_details(
            session=session, issue=issue, user=user, old_attrs=old_attrs, new_attrs=new_attrs
        )
        if journal is not None:
            await domain_events.issue_updated(session, issue, journal, user, before, changes)
        return journal

    async def _check_update_allowed(self, session: AsyncSession, issue: Issue, data: IssueUpdate, user: User) -> None:
        """The optimistic lock, the workflow transition and the field rules of the status the issue ends up in."""
        if data.lock_version != issue.lock_version:
            raise ConflictError(
                message=_("Issue was modified by another request. Reload and retry."),
                details={"current_lock_version": issue.lock_version},
            )

        # Workflow validation — before applying changes: the transition, and the
        # field rules of the status the issue ends up in, on every update.
        target_status_id = data.status_id if data.status_id is not None else issue.status_id
        await self.workflow_service.check_write(session, WorkflowWrite(issue, data, target_status_id), user)
        await issue_privacy.check_change(session, issue, data.is_private, user)
        # Only a change is checked, for the priority as for the assignee: one
        # switched off since stays on an issue that has it.
        if data.priority_id is not None and data.priority_id != issue.priority_id:
            await require_priority(session, data.priority_id)
        # Only a change is checked: an assignee sent back unchanged stays, even
        # one who has since become inactive or left the project.
        if data.assigned_to_id is not None and data.assigned_to_id != issue.assigned_to_id:
            project = await session.get(Project, issue.project_id)
            if project is None:
                raise NotFoundError(_("Project not found"))
            await check_assignee(session, project, data.assigned_to_id, user)

    async def _apply_category_and_version(self, session: AsyncSession, issue: Issue, data: IssueUpdate) -> None:
        """Set the category and the target version, each checked to belong to the issue's project."""
        if data.category_id is not None:
            await self._validate_category(session, data.category_id, issue.project_id)
            issue.category_id = data.category_id
        # fixed_version_id: use model_fields_set to distinguish "not provided"
        # (None default) from "explicitly set to null" (clear the field).
        if "fixed_version_id" in data.model_fields_set:
            if data.fixed_version_id is not None:
                await self._validate_fixed_version(session, data.fixed_version_id, issue.project_id)
            issue.fixed_version_id = data.fixed_version_id

    async def _apply_sprint(self, session: AsyncSession, issue: Issue, data: IssueUpdate) -> None:
        """Move the issue to the requested sprint (or out of every sprint)."""
        # Re-sending the sprint the issue is already in is not a change, so it
        # passes even when that sprint is completed.
        if "sprint_id" in data.model_fields_set and data.sprint_id != issue.sprint_id:
            if data.sprint_id is not None:
                await self.validate_sprint(session, data.sprint_id, issue.project_id)
            issue.sprint_id = data.sprint_id

    async def _apply_metadata(self, session: AsyncSession, issue: Issue, data: IssueUpdate) -> None:
        """Store the requested metadata, without computed keys, after validating the keys it changes."""
        if data.metadata is None:
            return
        # Strip project-derived (computed) metadata — it is never stored and
        # cannot be set/overridden by a client (see create()).
        project_settings = await load_project_settings(session, issue.project_id)
        stored_metadata = strip_computed(data.metadata, project_settings)
        # Validate the keys this update changes against the schemas of the
        # effective tracker (it may change in this same update). Keys left
        # as they were are not judged, so an old invalid value elsewhere
        # does not block the write, and a tracker change alone re-validates
        # nothing.
        effective_tracker_id = data.tracker_id if data.tracker_id is not None else issue.tracker_id
        await self._metadata_schema_service.validate_metadata(
            session,
            issue.project_id,
            effective_tracker_id,
            stored_metadata,
            previous=issue.issue_metadata or {},
        )
        issue.issue_metadata = stored_metadata

    async def _apply_hierarchy(self, session: AsyncSession, issue: Issue, data: IssueUpdate, user: User) -> None:
        """Move the issue under the requested parent, or refresh its ancestors' derived values.

        Convention: ``parent_id=0`` means "move to root"; ``parent_id=N``
        means "move under N". Both the old and the new parent recompute
        their derived attributes.
        """
        old_parent_id = issue.parent_id
        if data.parent_id is None:
            if _dates_or_progress_sent(data):
                # Scalar changes that affect parent derivation
                await self._nested_set.recalculate_ancestors(session, issue)
            return

        target_parent_id = data.parent_id if data.parent_id != 0 else None
        new_parent: Issue | None = None
        if target_parent_id is not None:
            new_parent = await self.load_parent(session, target_parent_id, issue.project_id, user)
            await self._nested_set.validate_parent(session, issue, new_parent)

        await self._nested_set.move_to_parent(session, issue, new_parent)

        # Recalculate old parent's attributes (it lost a child)
        if old_parent_id is not None:
            old_parent_result = await session.execute(select(Issue).where(Issue.id == old_parent_id))
            old_parent = old_parent_result.scalar_one_or_none()
            if old_parent is not None:
                await session.refresh(old_parent)
                await self._nested_set.recalculate_parent_attributes(session, old_parent)

        # Recalculate new parent's attributes (it gained a child)
        if new_parent is not None:
            await session.refresh(new_parent)
            await self._nested_set.recalculate_parent_attributes(session, new_parent)

    async def move(
        self,
        session: AsyncSession,
        issue: Issue,
        target_project: Project,
        user: User,
        notes: str | None = None,
        api_key_id: int | None = None,
    ) -> Issue:
        """Move *issue* to ``target_project``.

        Preserves history (journals/comments), relations, attachments, watchers,
        time entries, AI usage and stored metadata; time entries, running timers
        and AI usage logged on the issue move to the target project with it.
        A new per-project sequence number is assigned in the target; the old
        ``KEY-N`` keeps resolving via an ``IssueRefAlias``. The internal ``id``
        never changes.

        Project-scoped fields that do not carry across projects are cleared:
        fixed version, sprint, category and tag links, and the assignee when
        *user* may not assign issues of the target project to them
        (``issue_assignees``). Project-derived
        (computed) metadata recomputes automatically because it is never stored.

        The issue must be standalone — cross-project moves of a hierarchy are
        not supported; detach the issue from its parent and move/detach its
        children first.
        """
        if target_project.id == issue.project_id:
            raise ValidationError(
                message=_("Issue is already in this project."),
                field="target_project_key",
            )
        await agent_write_guard.issue_move(session, user, issue, target_project.id)

        # Guard hierarchy: refuse to orphan a subtree across projects.
        child_count = await session.scalar(select(func.count()).select_from(Issue).where(Issue.parent_id == issue.id))
        if issue.parent_id is not None or (child_count or 0) > 0:
            raise ValidationError(
                message=_(
                    "Cannot move an issue that is part of a hierarchy. Detach it from its "
                    "parent and move or detach its children first."
                ),
                field="target_project_key",
            )

        new_assignee_id = await assignable_or_none(session, target_project, issue.assigned_to_id, user)
        # The fields the move clears, judged by the field rules where the issue is now; where it goes,
        # the issue arrives in its status as a new issue would.
        move = self.workflow_service.move(issue, new_assignee_id)
        await self.workflow_service.check_write(session, move, user)
        arriving = {name: move.data.get(name, getattr(issue, name)) for name in FIELD_RULE_FIELDS}
        await self.workflow_service.initial_status(
            session, target_project.id, issue.tracker_id, issue.status_id, arriving, user
        )

        old_project_key = issue.project_key
        old_seq = issue.sequence_number
        before = domain_events.IssueSnapshot.of(issue)

        # Keep the old display key resolvable after the move.
        session.add(
            IssueRefAlias(
                old_project_key=old_project_key,
                old_sequence_number=old_seq,
                issue_id=issue.id,
            )
        )

        # Atomic per-project sequence increment in the target (same mechanism as create()).
        result = await session.execute(
            update(Project)
            .where(Project.id == target_project.id)
            .values(issue_sequence=Project.issue_sequence + 1)
            .returning(Project.issue_sequence, Project.key)
        )
        seq, key = result.one()

        issue.project_id = target_project.id
        issue.project_key = key
        issue.sequence_number = seq
        # Clear project-scoped fields that don't belong to the target project.
        issue.fixed_version_id = None
        issue.sprint_id = None
        issue.category_id = None
        issue.assigned_to_id = new_assignee_id

        # Tags are project-scoped — drop the source project's tag links.
        await session.execute(delete(TagLink).where(TagLink.issue_id == issue.id))

        await session.flush()

        # Re-sync denormalized project_id on issue-attached rows.
        await session.execute(update(Journal).where(Journal.issue_id == issue.id).values(project_id=target_project.id))
        await session.execute(
            update(Notification).where(Notification.issue_id == issue.id).values(project_id=target_project.id)
        )
        await session.execute(
            update(TimeEntry).where(TimeEntry.issue_id == issue.id).values(project_id=target_project.id)
        )
        await session.execute(
            update(ActiveTimer).where(ActiveTimer.issue_id == issue.id).values(project_id=target_project.id)
        )
        # AI usage on the issue follows it too: its reports and visibility rules
        # expect the issue to live in the entry's project.
        await session.execute(
            update(AiUsageEntry).where(AiUsageEntry.issue_id == issue.id).values(project_id=target_project.id)
        )
        # So do the agent sessions' links to it.
        await AgentWorkSessionService().issue_moved(session, issue.id, target_project.id)

        # Record the move in the issue history (notes-only journal entry).
        snapshot = {attr: getattr(issue, attr) for attr, _label in _JOURNALIZED_ATTRS}
        move_note = _("Moved from {old} to {new}.").format(old=f"{old_project_key}-{old_seq}", new=issue.display_key)
        if notes:
            move_note = f"{move_note}\n\n{notes}"
        journal = await self._journal_service.record_change(
            session=session,
            issue=issue,
            user=user,
            old_attrs=snapshot,
            new_attrs=snapshot,
            notes=move_note,
            api_key_id=api_key_id,
        )
        await domain_events.issue_moved(session, issue, journal, user, before)

        logger.info(
            "Moved issue id=%d from %s-%d to %s by user %d",
            issue.id,
            old_project_key,
            old_seq,
            issue.display_key,
            user.id,
        )
        return issue

    async def delete(self, session: AsyncSession, issue: Issue, actor: User | None = None) -> None:
        """Delete an issue permanently.

        An issue with subtasks is refused (``ConflictError``): deleting it would
        take the whole subtree with it (``root_id`` cascades) or leave the
        subtasks pointing into a tree that no longer has them. Delete the
        subtasks, or move them to another parent, first.

        When the deleted issue has a parent, recalculate the parent's derived
        attributes after deletion since one child has been removed.

        ``actor`` is who deleted it, for the ``issue.deleted`` webhook event
        and the "on behalf of" guard; every caller an agent can reach passes it.
        """
        if actor is not None:
            await agent_write_guard.issue_delete(session, actor, issue)
        subtasks = await session.scalar(select(func.count()).select_from(Issue).where(Issue.parent_id == issue.id))
        if subtasks:
            raise ConflictError(
                message=_("%(key)s has %(count)d subtask(s). Delete them or move them to another parent first.")
                % {"key": issue.display_key, "count": subtasks}
            )

        parent_id = issue.parent_id
        display_key = issue.display_key
        issue_id = issue.id

        await domain_events.issue_deleted(session, issue, actor)

        await session.delete(issue)
        await session.flush()
        logger.info("Deleted issue id=%d key=%s", issue_id, display_key)

        # Recalculate parent attributes since a child was removed
        if parent_id is not None:
            parent_result = await session.execute(select(Issue).where(Issue.id == parent_id))
            parent = parent_result.scalar_one_or_none()
            if parent is not None:
                await self._nested_set.recalculate_parent_attributes(session, parent)

    async def resolve_status_filter(self, session: AsyncSession, value: str | int) -> int:
        """Resolve a status filter value to a concrete status id.

        Accepts a numeric status id or a status name (case-insensitive,
        surrounding whitespace ignored). The sentinels ``open``, ``closed`` and
        ``all`` are handled by the caller and never reach this method.

        Raises ``ValidationError`` when the value matches no known status —
        an unrecognised filter must fail loudly rather than silently widen the
        result set to every issue.
        """
        try:
            return int(value)
        except TypeError, ValueError:
            pass

        name = str(value).strip()
        result = await session.execute(select(IssueStatus).where(func.lower(IssueStatus.name) == name.lower()))
        status = result.scalars().first()
        if status is not None:
            return status.id

        known_result = await session.execute(select(IssueStatus.name).order_by(IssueStatus.position))
        known = ", ".join(known_result.scalars().all())
        raise ValidationError(
            message=_(
                "Unknown status filter '{value}'. Use 'open', 'closed', 'all', a status id, or one of: {known}"
            ).format(value=value, known=known),
            field="status",
        )

    async def list_issues(
        self,
        session: AsyncSession,
        project_id: int | None,
        filters: dict,
        sort: str,
        offset: int,
        limit: int,
        user: User,
    ) -> tuple[list[Issue], int]:
        """List issues with filtering, sorting, and pagination.

        Returns a ``(issues, total_count)`` tuple.

        Parameters
        ----------
        project_id:
            Scope results to a specific project when provided.
        filters:
            Dict matching IssueFilters fields (status, tracker_id, …).
        sort:
            Comma-separated ``field:direction`` pairs, e.g.
            ``"priority_id:desc,updated_at:desc"``.
            Defaults to ``"created_at:desc"``.
        offset, limit:
            Pagination parameters.
        user:
            Whose roles and ``issues_visibility`` setting filter the results.
            Admins are not filtered.
        """
        stmt = (await self.filtered_issues_select(session, project_id, filters, user, select(Issue))).options(
            selectinload(Issue.tracker),
            selectinload(Issue.status),
            selectinload(Issue.priority),
            selectinload(Issue.category),
            selectinload(Issue.author),
            selectinload(Issue.assigned_to),
            selectinload(Issue.fixed_version),
        )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total_count = (await session.execute(count_stmt)).scalar_one()

        stmt = stmt.order_by(*_issue_order_by(sort)).offset(offset).limit(limit)
        issues = list((await session.execute(stmt)).scalars().all())
        return issues, total_count

    async def filtered_issues_select(
        self,
        session: AsyncSession,
        project_id: int | None,
        filters: dict,
        user: User,
        stmt: Select[Any],
    ) -> Select[Any]:
        """*stmt* (a SELECT over issues) narrowed as :meth:`list_issues` narrows: project, visibility, filters.

        Unordered and unpaged, so a caller can sum over every issue the list
        would show (``select(Issue.id)`` as a subquery, for example).
        """
        if project_id is not None:
            stmt = stmt.where(Issue.project_id == project_id)
        stmt = await self._visibility_where(session, stmt, project_id, user)
        return await self._apply_filters(session, stmt, filters)

    async def board_lanes(
        self,
        session: AsyncSession,
        project_id: int | None,
        filters: dict,
        sort: str,
        user: User,
        *,
        per_lane: int,
        lane_pages: dict[int, int] | None = None,
        where: Iterable[ColumnElement[bool]] = (),
        with_ids: bool = False,
    ) -> BoardLanes:
        """One page of every status lane of a board, and each lane's total, in a constant number of queries.

        The issues are the ones :meth:`list_issues` would list for *filters*
        (and the extra *where* conditions, such as a sprint), split by status.
        Each lane shows page ``lane_pages[status_id]`` (default 1) of
        *per_lane* cards in the *sort* order; a page past the end of its lane
        is moved back to the lane's last page. One grouped count, one ranked
        query (``row_number()`` per status), and the eager loads of the cards;
        *with_ids* adds one query for the ids of every listed issue (all pages).
        """
        stmt = select(Issue)
        if project_id is not None:
            stmt = stmt.where(Issue.project_id == project_id)
        stmt = await self._visibility_where(session, stmt, project_id, user)
        stmt = await self._apply_filters(session, stmt, filters)
        stmt = stmt.where(*where)

        listed = stmt.with_only_columns(Issue.id, Issue.status_id).subquery()
        count_rows = await session.execute(select(listed.c.status_id, func.count()).group_by(listed.c.status_id))
        counts = {int(sid): int(n) for sid, n in count_rows.all() if sid is not None}
        ids = [int(i) for i in (await session.execute(select(listed.c.id))).scalars()] if with_ids else []

        pages: dict[int, int] = {}
        for sid, page in (lane_pages or {}).items():
            last = max(1, -(-counts.get(sid, 0) // per_lane))
            if page > 1:
                pages[sid] = min(page, last)
        lanes = BoardLanes(counts=counts, pages=pages, per_lane=per_lane, ids=ids)
        if not counts:
            return lanes

        rank = func.row_number().over(partition_by=Issue.status_id, order_by=_issue_order_by(sort)).label("rank")
        ranked = stmt.with_only_columns(Issue.id, Issue.status_id, rank).subquery()
        skip = (
            case({sid: (page - 1) * per_lane for sid, page in pages.items()}, value=ranked.c.status_id, else_=0)
            if pages
            else literal(0)
        )
        cards_stmt = (
            select(Issue)
            .join(ranked, ranked.c.id == Issue.id)
            .where(ranked.c.rank > skip, ranked.c.rank <= skip + per_lane)
            .order_by(ranked.c.status_id, ranked.c.rank)
            .options(
                selectinload(Issue.tracker),
                selectinload(Issue.status),
                selectinload(Issue.priority),
                selectinload(Issue.assigned_to),
            )
        )
        for issue in (await session.execute(cards_stmt)).scalars().all():
            lanes.cards.setdefault(issue.status_id, []).append(issue)
        return lanes

    async def _visibility_where(
        self, session: AsyncSession, stmt: Select[Any], project_id: int | None, user: User
    ) -> Select[Any]:
        """*stmt* narrowed to the issues *user* may see (an API key's project limit and the issue module included)."""
        key_limit = scope_clause(Issue.project_id)
        if key_limit is not None:
            stmt = stmt.where(key_limit)
        if project_id is None:
            across_projects = await self.visible_issues_clause(session, user)
            return stmt if across_projects is None else stmt.where(across_projects)
        project = await session.get(Project, project_id)
        if project is None:
            return stmt
        in_project = await self.project_visible_issues_clause(session, user, project)
        return stmt if in_project is None else stmt.where(in_project)

    async def _apply_filters(self, session: AsyncSession, stmt: Select[Any], filters: dict) -> Select[Any]:
        """*stmt* narrowed by the list filters: status, the FK fields, subject text, dates and metadata pairs."""
        status_filter = filters.get("status", "open")
        if status_filter in ("open", "closed"):
            closed = IssueStatus.category == "closed" if status_filter == "closed" else IssueStatus.category != "closed"
            stmt = stmt.join(IssueStatus, Issue.status_id == IssueStatus.id).where(closed)
        elif status_filter not in (None, "all"):
            sid = await self.resolve_status_filter(session, status_filter)
            stmt = stmt.where(Issue.status_id == sid)
        stmt = stmt.where(*_field_conditions(filters))
        return stmt.where(*_metadata_conditions(filters.get("metadata_filters")))

    async def list_attachments(
        self,
        session: AsyncSession,
        issue_id: int,
    ) -> list[Any]:
        """Load the full attachment list for an issue, including author."""
        from specivo.models.attachment import Attachment

        return list(
            (
                await session.execute(
                    select(Attachment)
                    .where(Attachment.container_type == "Issue", Attachment.container_id == issue_id)
                    .options(selectinload(Attachment.author))
                    .order_by(Attachment.created_at.desc())
                )
            )
            .scalars()
            .all()
        )

    async def autocomplete(
        self,
        session: AsyncSession,
        query: str,
        user: User,
        limit: int = 10,
        *,
        project_keys: Collection[str] | None = None,
        offset: int = 0,
        module_gate: bool = False,
    ) -> list[dict]:
        """Search issues by key or subject for autocomplete.

        With *module_gate* only issues of projects with issue tracking on are offered (the link pickers).

        Returns only issues *user* may see, filtered by ``visible_issues_clause``
        so autocomplete never exposes more than issue listing does.

        *project_keys* narrows the search to those projects (an empty
        collection matches nothing); with it an empty *query* lists the most
        recently updated issues, so a picker can show suggestions before the
        user types. *offset* pages through the matches.
        """
        q = query.strip()
        if project_keys is not None and not project_keys:
            return []
        if not q and project_keys is None:
            return []

        # Escape LIKE wildcards in user input
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        # display_key is a Python property (project_key + '-' + sequence_number),
        # so we construct it as a SQL expression for filtering and selection.
        display_key_expr = func.concat(Issue.project_key, "-", Issue.sequence_number)

        stmt = (
            select(
                display_key_expr.label("display_key"),
                Issue.project_key,
                Issue.subject,
                IssueStatus.name.label("status_name"),
            )
            .join(IssueStatus, Issue.status_id == IssueStatus.id)
            .order_by(Issue.updated_at.desc(), Issue.id.desc())
            .offset(offset)
            .limit(limit)
        )
        if q:
            stmt = stmt.where(
                or_(
                    display_key_expr.ilike(f"%{escaped}%", escape="\\"),
                    Issue.subject.ilike(f"%{escaped}%", escape="\\"),
                )
            )
        if project_keys is not None:
            stmt = stmt.where(Issue.project_key.in_(sorted(project_keys)))

        if module_gate:
            from specivo.services.issue_module_clause import module_visible_issues_clause

            stmt = stmt.where(await module_visible_issues_clause(session, user))
        else:
            visibility = await self.visible_issues_clause(session, user)
            if visibility is not None:
                stmt = stmt.where(visibility)

        rows = (await session.execute(stmt)).all()
        return [
            {
                "key": row.display_key,
                "subject": row.subject,
                "project_key": row.project_key,
                "status": row.status_name,
            }
            for row in rows
        ]
