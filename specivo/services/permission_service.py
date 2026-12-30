"""Permission keys, role resolution and the permission check.

Who may do what in a project is decided here and nowhere else.
``get_user_roles`` resolves the roles a user holds in a project, and every
access decision derives from it: ``check_permission``, issue visibility in
``IssueService``, time entry visibility in ``TimeEntryService``, AI usage
visibility in ``AiUsageService`` and, mirrored in SQL, the search visibility
CTE. User visibility (``user_listing.visible_users_clause``)
is the one cross-project rule, and it reads the same membership roles.

Role resolution
---------------
- **Member** — a ``members`` row held by the user, or by a user group the user
  belongs to (``member_principal_clause``): the roles on those rows and
  nothing else. A membership *replaces* the fallback below, even when its
  roles grant nothing.
- **Signed-in user without a membership, on a public project** — the seeded
  Non member role (``roles.builtin = 1``), plus the project's anonymous role
  when it applies, so a signed-in user never sees less than an anonymous
  visitor would.
- **The anonymous user** — only the project's anonymous role.
- **Anything else** (a private project, no membership) — no roles.

The *anonymous role* is transient. It is built from
``projects.anonymous_permissions`` capped at ``ANONYMOUS_PERMISSION_CEILING``,
and exists only while the instance switch is on, the project is public and
active, and the capped list is not empty. No ``roles`` row stands for it.
Its user and time entry visibility are the narrowest values, so holding it on
top of the Non member role never widens what a signed-in user sees.

Visibility settings
-------------------
Each role carries ``issues_visibility``, ``users_visibility`` and
``time_entries_visibility``. When a user holds several roles the most
permissive value wins, as in Redmine (``best_time_entries_visibility``,
``user_listing``, ``IssueService._best_visibility``). For time entries
only the roles granting ``view_time_entries`` count: without one, a user reads
no time entries in the project, not even their own.

Roles also carry ``ai_usage_visibility``, read through
``best_entries_visibility``. AI usage follows the same rule with
``view_ai_usage``, except that people always read the entries logged in their
own name (``AiUsageService``). ``entry_visibility_projects`` is the
cross-project form both entry kinds share.

``check_permission`` additionally denies the anonymous user anything outside
the ceiling before it looks at a single role.

Modules
-------
``check_permission`` ignores project modules. A permission whose catalogue
group names a module (``permission_catalogue``: ``view_wiki`` needs ``wiki``)
is decided together with that module by ``check_module_permission`` (one
project), ``module_access`` (the same, telling a switched-off module from a
missing permission) and ``projects_granting(..., module=True)`` (many
projects). A switched-off module binds admins too.

Caching
-------
Cached in ``session.info``, so the cache lives exactly as long as the
request's (or MCP tool call's) session and is never shared between
concurrent requests:

- every membership of the user (their own and their groups'), with its
  roles, read in one query for all projects (``_memberships``); it answers
  ``check_permission``, ``projects_granting``, ``require_project_access`` and
  ``user_listing.sees_all_users``;
- which projects have a module enabled (``enabled_module_cache``);
- the Non member role;
- the issue visibility filter built from those
  (``IssueService.visible_issues_clause``), which also read the anonymous
  access switch when it was built.

``clear_role_cache`` (and any rollback) forgets the roles and memberships;
the services that add, change or remove memberships and group members call
it, so a session that changes access and asks again sees the change. What
stays live: a project's anonymous role is resolved on every call from the
project and the instance switch (read by ``projects_granting`` only for a
project opting in), so a change to either applies to the next check.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi import Request
from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.session_hooks import session_hook
from specivo.core.sql_ids import id_in, id_not_in
from specivo.models.member import Member, MemberRole
from specivo.models.project import PROJECT_STATUS_ACTIVE, Project
from specivo.models.role import (
    AI_USAGE_VISIBILITY_ALL,
    AI_USAGE_VISIBILITY_OWN,
    TIME_ENTRIES_VISIBILITY_ALL,
    TIME_ENTRIES_VISIBILITY_OWN,
    USERS_VISIBILITY_ALL,
    USERS_VISIBILITY_MEMBERS,
    Role,
    RoleBuiltin,
)
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.services import acting_principal
from specivo.services.api_key_scope import acts_as_admin, admin_reaches, project_in_scope
from specivo.services.enabled_module_cache import clear_module_cache, modules_of, projects_with_module, remember_modules
from specivo.services.project_key_cache import clear_project_key_cache

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Permission keys
# ---------------------------------------------------------------------------


class Permission(StrEnum):
    """Canonical permission keys.

    Subclassing ``StrEnum`` keeps each member's string value identical to its
    name, so members are drop-in replacements for the raw strings stored in
    ``roles.permissions`` JSONB and accepted by ``check_permission()``. Prefer them to string literals.

    What each one means to people (labels, groups, prerequisites, the Non
    member ceiling) is ``permission_catalogue``, their kinds (read, write) ``permission_kinds``.
    """

    # --- Issues ---
    ADD_ISSUES = "add_issues"
    EDIT_ISSUES = "edit_issues"
    DELETE_ISSUES = "delete_issues"
    ADD_ISSUE_NOTES = "add_issue_notes"
    EDIT_OWN_NOTES = "edit_own_notes"
    EDIT_NOTES = "edit_notes"
    DELETE_OWN_NOTES = "delete_own_notes"
    DELETE_NOTES = "delete_notes"
    MANAGE_ISSUE_RELATIONS = "manage_issue_relations"
    MANAGE_SUBTASKS = "manage_subtasks"
    VIEW_ISSUES = "view_issues"
    VIEW_PRIVATE_NOTES = "view_private_notes"
    SET_ISSUES_PRIVATE = "set_issues_private"
    VIEW_PRIVATE_ISSUES = "view_private_issues"
    MANAGE_DECISIONS = "manage_decisions"
    MANAGE_CLIENTS = "manage_clients"
    # --- Project management ---
    MANAGE_MEMBERS = "manage_members"
    MANAGE_VERSIONS = "manage_versions"
    MANAGE_SPRINTS = "manage_sprints"
    MANAGE_RECURRING_TASKS = "manage_recurring_tasks"
    VIEW_WIKI = "view_wiki"
    MANAGE_WIKI = "manage_wiki"
    DELETE_WIKI_PAGES = "delete_wiki_pages"
    MANAGE_GLOSSARY = "manage_glossary"
    # --- Meetings ---
    VIEW_MEETINGS = "view_meetings"
    MANAGE_MEETINGS = "manage_meetings"
    DELETE_MEETINGS = "delete_meetings"
    # --- Conversations ---
    VIEW_CONVERSATIONS = "view_conversations"
    MANAGE_CONVERSATIONS = "manage_conversations"
    INGEST_CONVERSATIONS = "ingest_conversations"
    DELETE_CONVERSATIONS = "delete_conversations"
    # --- Time tracking ---
    VIEW_TIME_ENTRIES = "view_time_entries"
    LOG_TIME = "log_time"
    MANAGE_TIME_ENTRIES = "manage_time_entries"
    # --- AI usage ---
    VIEW_AI_USAGE = "view_ai_usage"
    LOG_AI_USAGE = "log_ai_usage"
    MANAGE_AI_USAGE = "manage_ai_usage"
    LOG_AI_USAGE_FOR_OTHERS = "log_ai_usage_for_others"
    # --- Admin ---
    MANAGE_PROJECT = "manage_project"


# The only permissions the anonymous user can ever hold. Mirrors
# ck_projects_anonymous_permissions_allowed, and is enforced again inside
# check_permission whatever a project's JSON says.
ANONYMOUS_PERMISSION_CEILING: frozenset[Permission] = frozenset({Permission.VIEW_ISSUES, Permission.VIEW_WIKI})

_CEILING_VALUES: frozenset[str] = frozenset(p.value for p in ANONYMOUS_PERMISSION_CEILING)

# Display name of the transient role an anonymous visitor holds.
ANONYMOUS_ROLE_NAME = "Anonymous"


def role_grants(permissions: Collection[Any], permission: str) -> bool:
    """Return ``True`` if *permissions* grants *permission*, directly or through ``"*"``."""
    return "*" in permissions or permission in permissions


# ---------------------------------------------------------------------------
# Membership predicate
# ---------------------------------------------------------------------------


def member_principal_clause(user_id: int) -> ColumnElement[bool]:
    """Return a predicate selecting the ``members`` rows that grant *user_id* access.

    A ``members`` row is held by exactly one principal: a user or a user
    group.  A row reaches *user_id* when it is the user's own row, or when it
    belongs to a group the user is in.  The ``OR`` keeps this to a single
    join-free predicate over ``members``, so the planner can still use
    ``uq_members_user_project`` / ``uq_members_group_project``.

    This is the one definition of "is this user a member"; use it for every
    membership read that feeds an access decision.  Membership rows looked up
    to be *edited* (add/update/remove a specific user's roles) must stay
    user-only and should not use this.
    """
    users_groups = select(UserGroupMember.group_id).where(UserGroupMember.user_id == user_id)
    return or_(Member.user_id == user_id, Member.group_id.in_(users_groups))


# ---------------------------------------------------------------------------
# Role resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResolvedRole:
    """A role as resolved for one user in one project.

    A detached snapshot rather than an ORM ``Role``: it is cached in
    ``session.info`` and must stay readable after the session commits, rolls
    back or expires its instances. The anonymous role has no row, so its
    ``id`` is None and ``transient`` is True.
    """

    id: int | None
    name: str
    permissions: frozenset[str]
    issues_visibility: str
    users_visibility: str = USERS_VISIBILITY_ALL
    time_entries_visibility: str = TIME_ENTRIES_VISIBILITY_ALL
    ai_usage_visibility: str = AI_USAGE_VISIBILITY_OWN
    builtin: int = RoleBuiltin.CUSTOM
    transient: bool = False

    @classmethod
    def of(cls, role: Role) -> ResolvedRole:
        return cls(
            id=role.id,
            name=role.name,
            permissions=frozenset(role.permissions or ()),
            issues_visibility=role.issues_visibility,
            users_visibility=role.users_visibility,
            time_entries_visibility=role.time_entries_visibility,
            ai_usage_visibility=role.ai_usage_visibility,
            builtin=role.builtin,
        )

    def grants(self, permission: str) -> bool:
        return role_grants(self.permissions, permission)


_ROLE_CACHE_KEY = "specivo.role_cache"
_NON_MEMBER_CACHE_KEY = "non_member"


def _role_cache(session: AsyncSession) -> dict[Any, Any]:
    cache: dict[Any, Any] = session.info.setdefault(_ROLE_CACHE_KEY, {})
    return cache


def role_cache(session: AsyncSession) -> dict[Any, Any]:
    """The per-session cache of resolved roles and memberships (and what is derived from them)."""
    return _role_cache(session)


def clear_role_cache(session: AsyncSession) -> None:
    """Forget the roles resolved through *session*, and the module answers with them.

    Only needed when a session changes memberships or roles and then asks
    again, or checks access again from fresh rows (a recheck under a lock);
    each request and MCP tool call starts with a fresh session and so with an
    empty cache. The module answers (``enabled_module_cache``) and the
    resolved project keys (``project_key_cache``) go too: a recheck must see a
    module another session switched off meanwhile, as it sees a role taken
    away, and a loop that reuses one session starts each unit of work fresh.
    """
    session.info.pop(_ROLE_CACHE_KEY, None)
    clear_module_cache(session)
    clear_project_key_cache(session)


@session_hook("after_soft_rollback")
def _forget_roles_on_rollback(session: Session, _previous_transaction: Any) -> None:
    """A rolled-back transaction or savepoint may have added the memberships the cache holds."""
    session.info.pop(_ROLE_CACHE_KEY, None)


async def _memberships(session: AsyncSession, user: User) -> dict[int, tuple[ResolvedRole, ...]]:
    """The roles of every membership *user* holds, by project; one query per session.

    The union of the user's own rows and every row held by a group they are
    in, deduplicated per project. A membership that carries no roles still
    counts and maps to an empty tuple. Read once for all projects: a page
    checks permissions in its project, filters issues across every project the
    user is in and lists people, and all of that reads these rows. It brings
    the projects' modules along (``enabled_module_cache``): most permissions
    are asked for with their module, and the sidebar asks in every project.
    """
    cache = _role_cache(session)
    key = ("memberships", user.id)
    if key not in cache:
        rows = await session.execute(
            select(Member.project_id, Role, modules_of(Member.project_id))
            .select_from(Member)
            .outerjoin(MemberRole, MemberRole.member_id == Member.id)
            .outerjoin(Role, Role.id == MemberRole.role_id)
            .where(member_principal_clause(user.id))
        )
        by_project: dict[int, dict[int, ResolvedRole]] = {}
        for project_id, role, modules in rows:
            if project_id not in by_project:
                remember_modules(session, project_id, modules)
            roles = by_project.setdefault(project_id, {})
            if role is not None and role.id not in roles:
                roles[role.id] = ResolvedRole.of(role)
        cache[key] = {project_id: tuple(roles.values()) for project_id, roles in by_project.items()}
    memberships: dict[int, tuple[ResolvedRole, ...]] = cache[key]
    return memberships


async def _membership_roles(session: AsyncSession, user: User, project: Project) -> tuple[ResolvedRole, ...] | None:
    """Return the roles *user*'s membership rows carry on *project*, or None without a membership row.

    The union of the user's own row and every row held by a group they are in,
    deduplicated. A membership row that carries no roles still counts as a
    membership and yields an empty tuple, not None.
    """
    return (await _memberships(session, user)).get(project.id)


async def membership_roles(session: AsyncSession, user: User, project: Project) -> tuple[ResolvedRole, ...] | None:
    """The roles *user*'s membership rows carry on *project*, or None without one; cached per session."""
    return await _membership_roles(session, user, project)


async def user_memberships(session: AsyncSession, user: User) -> dict[int, tuple[ResolvedRole, ...]]:
    """The roles of every membership *user* holds, by project id (see ``_memberships``); cached per session."""
    return await _memberships(session, user)


async def get_non_member_role(session: AsyncSession) -> ResolvedRole | None:
    """Return the seeded Non member role, cached per session.

    Returns None, with a warning, only when the row is missing, which means the
    database was not migrated.
    """
    cache = _role_cache(session)
    if _NON_MEMBER_CACHE_KEY not in cache:
        role = (await session.execute(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))).scalar_one_or_none()
        if role is None:
            logger.warning("The Non member role is missing; run the database migrations to restore it")
        cache[_NON_MEMBER_CACHE_KEY] = ResolvedRole.of(role) if role is not None else None
    non_member: ResolvedRole | None = cache[_NON_MEMBER_CACHE_KEY]
    return non_member


async def anonymous_role(session: AsyncSession, project: Project) -> ResolvedRole | None:
    """Return *project*'s transient anonymous role, or None when anonymous access does not apply there.

    It applies only while the instance switch is on, the project is public and
    active, and its anonymous permissions, capped at the ceiling, are not
    empty. Never cached: the switch is read from the database on every call.
    """
    permissions = frozenset(project.anonymous_permissions or ()) & _CEILING_VALUES
    if not permissions or not project.is_public or project.status != PROJECT_STATUS_ACTIVE:
        return None

    from specivo.services.anonymous_access_service import is_anonymous_access_enabled

    if not await is_anonymous_access_enabled(session):
        return None
    return ResolvedRole(
        id=None,
        name=ANONYMOUS_ROLE_NAME,
        permissions=permissions,
        issues_visibility="default",
        # The narrowest values: on top of the Non member role they never widen anything.
        users_visibility=USERS_VISIBILITY_MEMBERS,
        time_entries_visibility=TIME_ENTRIES_VISIBILITY_OWN,
        ai_usage_visibility=AI_USAGE_VISIBILITY_OWN,
        transient=True,
    )


async def get_user_roles(session: AsyncSession, user: User, project: Project) -> list[ResolvedRole]:
    """Return the roles *user* holds in *project*, following the rules in the module docstring.

    Admins are resolved like anyone else; callers short-circuit them. A
    project outside the authenticating API key's project limit yields no
    roles (``specivo.services.api_key_scope``).
    """
    if not project_in_scope(project.id):
        return []
    if user.is_anonymous:
        anonymous = await anonymous_role(session, project)
        return [anonymous] if anonymous is not None else []

    membership = await _membership_roles(session, user, project)
    if membership is not None:
        return list(membership)

    if not project.is_public:
        return []

    roles: list[ResolvedRole] = []
    non_member = await get_non_member_role(session)
    if non_member is not None:
        roles.append(non_member)
    anonymous = await anonymous_role(session, project)
    if anonymous is not None:
        roles.append(anonymous)
    return roles


# ---------------------------------------------------------------------------
# Visibility of time entries and users
# ---------------------------------------------------------------------------


def best_entries_visibility(visibilities: Iterable[str]) -> str | None:
    """Return the most permissive of some roles' entry visibility values (``"all"`` or ``"own"``).

    *visibilities* must come only from the roles that grant the matching view
    permission (``view_time_entries``, ``view_ai_usage``): a role without
    the permission contributes nothing, whatever its setting.
    None when no such role exists, ``"own"`` when every one is ``"own"``,
    otherwise ``"all"``.
    """
    seen = set(visibilities)
    if not seen:
        return None
    if seen <= {TIME_ENTRIES_VISIBILITY_OWN}:
        return TIME_ENTRIES_VISIBILITY_OWN
    return TIME_ENTRIES_VISIBILITY_ALL


def best_time_entries_visibility(visibilities: Iterable[str]) -> str | None:
    """Return the most permissive of the roles' ``time_entries_visibility`` values.

    *visibilities* must come only from the roles that grant
    ``view_time_entries``, as in Redmine: a role without the permission
    contributes nothing, whatever its setting. None when no such role exists
    (the user reads no entries at all), ``"own"`` when every one is
    ``"own"``, otherwise ``"all"``.
    """
    return best_entries_visibility(visibilities)


async def time_entries_visibility(session: AsyncSession, user: User, project: Project) -> str | None:
    """Return the time entries *user* may read in *project*: ``"all"``, ``"own"`` or None for none.

    Admins see all. Everyone else follows the roles from ``get_user_roles``
    that grant ``view_time_entries``; the anonymous user never holds it
    (``ANONYMOUS_PERMISSION_CEILING``).
    """
    if not project_in_scope(project.id):
        return None
    if acts_as_admin(user):
        return TIME_ENTRIES_VISIBILITY_ALL
    if user.is_anonymous:
        return None
    roles = await get_user_roles(session, user, project)
    return best_time_entries_visibility(
        role.time_entries_visibility for role in roles if role.grants(Permission.VIEW_TIME_ENTRIES)
    )


async def ai_usage_visibility(session: AsyncSession, user: User, project: Project) -> str | None:
    """Return the AI usage entries *user* may read in *project* beyond their own: ``"all"``, ``"own"`` or None.

    Mirrors ``time_entries_visibility`` with ``view_ai_usage`` and
    ``ai_usage_visibility``. Entries logged in the user's own name are always
    readable whatever this returns (``AiUsageService`` adds them).
    """
    if not project_in_scope(project.id):
        return None
    if acts_as_admin(user):
        return AI_USAGE_VISIBILITY_ALL
    if user.is_anonymous:
        return None
    roles = await get_user_roles(session, user, project)
    return best_entries_visibility(role.ai_usage_visibility for role in roles if role.grants(Permission.VIEW_AI_USAGE))


@dataclass(frozen=True, slots=True)
class EntryVisibilityProjects:
    """Which entries of one kind (time, AI usage) a user reads in each project, across projects.

    The cross-project form of ``time_entries_visibility`` /
    ``ai_usage_visibility``, read in one membership query by
    :func:`entry_visibility_projects`: projects where the user's roles show
    every entry, projects where they show only the user's own, every project
    the user holds a membership on, and what the Non member role shows on a
    public project without one (None: nothing).
    """

    everything: tuple[int, ...]
    own_only: tuple[int, ...]
    member_projects: tuple[int, ...]
    public_visibility: str | None

    def clause(self, project_column: Any, own: ColumnElement[bool] | None = None) -> ColumnElement[bool]:
        """Return the predicate over *project_column* this map allows.

        *own* selects the user's own entries; projects (and public projects)
        that show only those are left out when it is None, for callers that
        add the user's own entries on their own terms.
        """
        visible: list[ColumnElement[bool]] = []
        if self.everything:
            visible.append(id_in(project_column, self.everything))
        if own is not None and self.own_only:
            visible.append(and_(id_in(project_column, self.own_only), own))
        public_all = self.public_visibility == TIME_ENTRIES_VISIBILITY_ALL
        if self.public_visibility is not None and (public_all or own is not None):
            public = select(Project.id).where(Project.is_public.is_(True), Project.deleting_at.is_(None))
            if self.member_projects:
                public = public.where(id_not_in(Project.id, self.member_projects))
            public_clause: ColumnElement[bool] = project_column.in_(public)
            if not public_all and own is not None:
                public_clause = and_(public_clause, own)
            visible.append(public_clause)
        if not visible:
            return false()
        return or_(*visible)


async def entry_visibility_projects(
    session: AsyncSession, user: User, permission: Permission, visibility_attribute: str
) -> EntryVisibilityProjects:
    """Return, per project, which entries *user*'s roles show: the shared core of the entry visibility clauses.

    Only roles granting *permission* count, with their *visibility_attribute*
    (``time_entries_visibility`` or ``ai_usage_visibility``); the most
    permissive value wins per project. A membership replaces the Non member
    fallback even when its roles grant nothing. Callers handle admins, the
    anonymous user and the API key project limit.
    """
    visibility_column = getattr(Role, visibility_attribute)
    rows = await session.execute(
        select(Member.project_id, Role.permissions, visibility_column)
        .select_from(Member)
        .join(Project, Project.id == Member.project_id)
        .outerjoin(MemberRole, MemberRole.member_id == Member.id)
        .outerjoin(Role, Role.id == MemberRole.role_id)
        .where(member_principal_clause(user.id), Project.deleting_at.is_(None))
    )
    by_project: dict[int, set[str]] = {}
    for project_id, permissions, visibility in rows:
        values = by_project.setdefault(project_id, set())
        if visibility is not None and role_grants(permissions or (), permission):
            values.add(visibility)
    best = {project_id: best_entries_visibility(values) for project_id, values in by_project.items()}
    non_member = await get_non_member_role(session)
    public_visibility: str | None = None
    if non_member is not None and non_member.grants(permission):
        public_visibility = getattr(non_member, visibility_attribute)
    return EntryVisibilityProjects(
        everything=tuple(sorted(pid for pid, value in best.items() if value == TIME_ENTRIES_VISIBILITY_ALL)),
        own_only=tuple(sorted(pid for pid, value in best.items() if value == TIME_ENTRIES_VISIBILITY_OWN)),
        member_projects=tuple(sorted(by_project)),
        public_visibility=public_visibility,
    )


# ---------------------------------------------------------------------------
# Core check
# ---------------------------------------------------------------------------


async def check_permission(
    user: User,
    project_id: int | None,
    permission: str | Permission,
    session: AsyncSession,
    request: Request | None = None,
) -> bool:
    """Return ``True`` if *user* holds *permission* in the project.

    Resolution order:
    1. The anonymous user is denied anything outside
       ``ANONYMOUS_PERMISSION_CEILING``, before anything else is consulted.
    2. A project outside the authenticating API key's project limit is
       denied, admin or not; so is a project-less (global) permission
       (``specivo.services.api_key_scope``).
    3. Admins have all permissions without fetching a project on each call.
       Callers resolve live project ids first (for example via ProjectService or
       a project visibility clause). The bypass assumes a live project id.
    4. Any role from ``get_user_roles`` granting *permission* or ``"*"``; for a ``READ``
       permission (``permission_kinds``), an agent's person must hold it too (:func:`_person_reads`).
    """
    if user.is_anonymous and permission not in ANONYMOUS_PERMISSION_CEILING:
        return False

    if not project_in_scope(project_id):
        return False

    if admin_reaches(user, project_id):
        return True

    if project_id is None:
        return False

    project = await session.get(Project, project_id)
    if project is None or project.deleting_at is not None:
        return False

    roles = await get_user_roles(session, user, project)
    granted = await _roles_grant(session, user, roles, permission, project_id)

    # A refusal is audited (non-critical — never block permission checks); a
    # grant is not, as it would be one row per page view. The event goes to
    # request.state.audit_events, which AuditBatchMiddleware writes after the
    # response in a session of its own, so it survives the 403's rollback.
    if request is not None and not granted:
        try:
            from specivo.services.security_audit_service import SecurityAuditService

            await SecurityAuditService().log_access_denied(
                session=session,
                user_id=user.id,
                request=request,
                project_id=project_id,
                permission=permission,
            )
        except Exception:
            logger.warning("Security audit logging failed", exc_info=True)

    return granted


async def projects_granting(
    session: AsyncSession,
    user: User,
    projects: Iterable[Project],
    permission: str | Permission,
    *,
    module: str | bool = False,
) -> set[int]:
    """Return the ids of *projects* in which ``check_permission`` would grant *permission* to *user*.

    The set-based form of ``check_permission`` for listings that would
    otherwise check project by project: the same rules (anonymous ceiling,
    API key project limit, admin bypass, membership roles, else the Non member
    and anonymous roles of a public project) in one membership query.

    *module* additionally keeps only the projects with a module enabled, the
    set-based form of ``check_module_permission``: ``True`` names the module
    of the permission's catalogue group (``permission_module``; a permission
    without one is not narrowed), a string names a module outright, and
    ``False`` (the default) ignores modules, as ``check_permission`` does.
    The module gate applies to admins too: an admin reads no wiki page of a
    project whose wiki is switched off.
    """
    granted = await _projects_granting(session, user, projects, permission)
    wanted = _wanted_module(permission, module) if module is not False else None
    if wanted is None or not granted:
        return granted
    return granted & await projects_with_module(session, granted, wanted)


def _live_project_in_scope(project: Project) -> bool:
    return project.deleting_at is None and project_in_scope(project.id)


async def _projects_granting(
    session: AsyncSession,
    user: User,
    projects: Iterable[Project],
    permission: str | Permission,
) -> set[int]:
    projects = list(projects)
    if user.is_anonymous and permission not in ANONYMOUS_PERMISSION_CEILING:
        return set()
    reachable = list(filter(_live_project_in_scope, projects))
    if acts_as_admin(user):
        return {p.id for p in reachable if admin_reaches(user, p.id)}
    if not reachable:
        return set()

    switch = _AnonymousSwitch(session)
    if user.is_anonymous:
        return {p.id for p in reachable if await switch.grants(p, permission)}

    # The session's cached memberships, the rows ``check_permission`` reads too.
    memberships = await _memberships(session, user)
    granted = {p.id for p in reachable if any(role.grants(permission) for role in memberships.get(p.id, ()))}
    non_member: ResolvedRole | None = None
    for project in reachable:
        if project.id in memberships or not project.is_public:
            continue
        if non_member is None:
            non_member = await get_non_member_role(session)
        if (non_member is not None and non_member.grants(permission)) or await switch.grants(project, permission):
            granted.add(project.id)
    return await _narrowed_to_person(session, user, permission, reachable, granted)


async def _narrowed_to_person(
    session: AsyncSession, user: User, permission: str | Permission, reachable: list[Project], granted: set[int]
) -> set[int]:
    """*granted* (ids among *reachable*), kept for a read *permission* only where an agent's person holds it too."""
    if not granted or not _is_read(permission):
        return granted
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return granted
    if binding.person is None:
        return set()
    kept = [project for project in reachable if project.id in granted]
    return granted & await _projects_granting(session, binding.person, kept, permission)


def _is_read(permission: str | Permission) -> bool:
    """Whether every check of *permission* binds an agent to its person: a ``READ`` one (``permission_kinds``)."""
    from specivo.services.permission_kinds import binds_every_check

    return binds_every_check(permission)


async def _roles_grant(
    session: AsyncSession, user: User, roles: list[ResolvedRole], permission: str | Permission, project_id: int
) -> bool:
    """Whether one of *roles* grants *permission*, and for a read also the person an agent acts for holds it."""
    return any(role.grants(permission) for role in roles) and await _person_reads(session, user, permission, project_id)


async def _person_reads(session: AsyncSession, user: User, permission: str | Permission, project_id: int) -> bool:
    """Whether the person an agent acts for holds read *permission* too; True for any other caller or permission.

    An agent never reads more than its person (``acting_principal.read_binding``):
    a ``READ`` permission counts for the agent only while its person holds it in the project as well. Writes,
    and reads gated on a write permission, check the person on their own paths (``acting_principal.require``,
    ``agent_read_guard``).
    """
    if not _is_read(permission):
        return True
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return True
    return binding.person is not None and await check_permission(binding.person, project_id, permission, session)


class _AnonymousSwitch:
    """The anonymous access switch, read at most once, and only for a public, active project opting in."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._on: bool | None = None

    async def grants(self, project: Project, permission: str | Permission) -> bool:
        opted_in = (
            project.is_public
            and project.status == PROJECT_STATUS_ACTIVE
            and str(permission) in (frozenset(project.anonymous_permissions or ()) & _CEILING_VALUES)
        )
        if not opted_in:
            return False
        if self._on is None:
            from specivo.services.anonymous_access_service import is_anonymous_access_enabled

            self._on = await is_anonymous_access_enabled(self._session)
        return self._on


# ---------------------------------------------------------------------------
# Module-aware checks
# ---------------------------------------------------------------------------


def permission_module(permission: str | Permission) -> str | None:
    """Return the project module *permission* depends on (its catalogue group's), or None.

    See ``permission_catalogue.permission_module``; an unknown key raises ``ValueError``.
    """
    from specivo.services.permission_catalogue import permission_module as catalogue_module

    return catalogue_module(str(permission))


def _wanted_module(permission: str | Permission, module: str | bool) -> str | None:
    """The module to check: *module* when named, else (``True``) the permission's catalogue module.

    An empty name raises ``ValueError``: it would match no project, and a
    caller meaning "derive it" must say ``True`` (or leave it out).
    """
    if module is True:
        return permission_module(permission)
    if not module:
        raise ValueError("A module name must not be empty")
    return str(module)


async def is_module_enabled(session: AsyncSession, project_id: int, module: str) -> bool:
    """Return True if *module* is enabled in the project (False for a project that does not exist).

    Read through the session's module cache (``enabled_module_cache``): one
    query per project and session, whichever module is asked about first.
    """
    return project_id in await projects_with_module(session, (project_id,), module)


class ModuleAccess(StrEnum):
    """The answer of ``module_access``: granted, or why not."""

    GRANTED = "granted"
    MODULE_DISABLED = "module_disabled"
    DENIED = "denied"


async def module_access(
    session: AsyncSession,
    user: User,
    project_id: int,
    permission: str | Permission,
    *,
    module: str | None = None,
    request: Request | None = None,
) -> ModuleAccess:
    """Decide *permission* in a project together with the module it depends on.

    The module is *module*, or else the one of the permission's catalogue
    group (``permission_module``). It is checked first and binds everyone,
    admins and the anonymous user included: a switched-off module is
    ``MODULE_DISABLED`` whatever the roles say. Then ``check_permission``
    decides, with its usual rules (anonymous ceiling, API key project limit,
    admin bypass, roles). A permission without a module is ``check_permission``
    alone.

    Callers that answer a switched-off module differently from a missing
    permission (a 404 against a 403, or another message) branch on the
    result; the rest use ``check_module_permission``.
    """
    wanted = _wanted_module(permission, True if module is None else module)
    if wanted is not None and not await is_module_enabled(session, project_id, wanted):
        return ModuleAccess.MODULE_DISABLED
    if not await check_permission(user, project_id, permission, session, request):
        return ModuleAccess.DENIED
    return ModuleAccess.GRANTED


async def check_module_permission(
    session: AsyncSession,
    user: User,
    project_id: int,
    permission: str | Permission,
    *,
    module: str | None = None,
    request: Request | None = None,
) -> bool:
    """Return True if the permission's module is enabled in the project and *user* holds *permission* there.

    The single-project form of ``projects_granting(..., module=True)``; see
    ``module_access`` for the rules.
    """
    answer = await module_access(session, user, project_id, permission, module=module, request=request)
    return answer is ModuleAccess.GRANTED
