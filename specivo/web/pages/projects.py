"""Web project pages: list, detail, settings, roadmap, version detail."""

from __future__ import annotations

import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PROJECT_COLORS, project_color_names
from specivo.core.database import DB_SESSION
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.services.computed_metadata_service import computed_values
from specivo.services.cross_project_suggestions import project_opted_in
from specivo.services.issue_service import IssueService
from specivo.services.link_suggestion_policy import keyword_threshold, suggestion_mode
from specivo.services.permission_service import (
    Permission,
    check_module_permission,
    check_permission,
    projects_with_module,
)
from specivo.services.project_service import ProjectService
from specivo.services.tag_service import TagService
from specivo.services.time_entry_service import HoursSplit, TimeEntryService
from specivo.services.version_service import (
    VERSION_SORT_DEFAULT,
    VERSION_SORT_PREFERENCE,
    VersionService,
    normalize_version_sort,
)
from specivo.web.deps import (
    ProjectByKeyForReader,
    WebUser,
    get_templates,
    get_web_reader,
    refuse_anonymous_web,
)
from specivo.web.project_reply_mail import reply_by_email_context

if TYPE_CHECKING:
    from specivo.models.user import User

router = APIRouter(tags=["web-projects"], include_in_schema=False)

_svc = ProjectService()
_version_svc = VersionService()
_issue_svc = IssueService()
_tag_svc = TagService()
_time_svc = TimeEntryService()

# Status code -> label mapping
_STATUS_LABELS = {1: "active", 5: "closed", 9: "archived"}


def _anonymous_modules(project: Project, wiki_on: set[int]) -> dict[str, bool]:
    """Which of the two readable areas *project* offers an anonymous visitor.

    Read off the row already loaded rather than resolved per project: every
    project in the anonymous list is public, active and opted in, so its
    ``anonymous_permissions`` is exactly what the anonymous role grants. A wiki
    opted in is still hidden while its module is off (*wiki_on* lacks it).
    """
    opted_in = project.anonymous_permissions or ()
    return {
        "issue_tracking": Permission.VIEW_ISSUES in opted_in,
        "wiki": Permission.VIEW_WIKI in opted_in and project.id in wiki_on,
    }


@router.get("/projects/", response_class=HTMLResponse)
async def projects_list(
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the project list page."""
    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)
    anonymous = user.is_anonymous

    # ``list_projects`` decides the set, so an anonymous visitor sees exactly
    # the public, active, opted-in projects — the listing cannot disagree with
    # what the project pages themselves would serve.
    projects, total = await _svc.list_projects(db, user, limit=500)

    # Build tree: group by parent_id, enrich with status labels.
    # If a child's parent is not in the visible set (private parent the
    # user can't see), the child appears as a root-level project.
    visible_ids = {p.id for p in projects}
    all_project_ids = list(visible_ids)

    # Batch-load stats for all visible projects. Not for an anonymous visitor:
    # the counts include private issues, and the member list names people. A
    # project opts in to its issues and its wiki being read, not to publishing
    # its team or how much work it is hiding.
    project_stats = {} if anonymous else await _svc.load_project_stats(db, all_project_ids, reader=user)
    wiki_on = await projects_with_module(db, all_project_ids, "wiki")

    by_parent: dict[int | None, list] = {}
    for p in projects:
        pstats = project_stats.get(p.id, {})
        open_count = pstats.get("open_count", 0)
        closed_count = pstats.get("closed_count", 0)
        total_issues = open_count + closed_count
        modules = _anonymous_modules(p, wiki_on) if anonymous else pstats.get("modules", {})
        item = {
            "project": p,
            "status_label": _STATUS_LABELS.get(p.status, "unknown"),
            "open_count": open_count,
            "closed_count": closed_count,
            "total_issues": total_issues,
            "closed_pct": round(closed_count / total_issues * 100) if total_issues > 0 else 0,
            # Distinct people reached by the project's memberships, direct or
            # through a group — the card shows faces, so it counts humans.
            "people_count": pstats.get("member_count", 0),
            "group_count": pstats.get("group_count", 0),
            "wiki_page_count": pstats.get("wiki_page_count", 0),
            "modules": modules,
            "members": pstats.get("members", []),
        }
        # Treat as root if parent is not visible to this user
        effective_parent = p.parent_id if p.parent_id in visible_ids else None
        by_parent.setdefault(effective_parent, []).append(item)

    root_projects = by_parent.get(None, [])

    # Build list of all projects for the parent dropdown in the create modal.
    # The modal is admin-only, so an anonymous visitor is not given the list.
    all_projects_for_dropdown = (
        []
        if anonymous
        else [
            {"key": p.key, "name": p.name}
            for p in sorted(projects, key=lambda x: x.name)
            if p.status == 1  # only active projects
        ]
    )

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/list.html",
        context={
            "user": user,
            "anonymous": anonymous,
            "active_page": "projects",
            "projects": root_projects,
            "children_by_parent": by_parent,
            "total": total,
            "project_colors": DEFAULT_PROJECT_COLORS,
            "project_color_names": project_color_names(),
            "all_projects": all_projects_for_dropdown,
        },
    )


@router.get("/projects/{key}/", response_class=HTMLResponse)
async def project_detail(
    key: str,
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the project detail/overview page."""
    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)
    anonymous = user.is_anonymous

    from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError
    from specivo.services.permission_service import Permission, check_permission

    try:
        # One lookup for both halves: a key naming no project and one naming a
        # project this visitor may not reach produce the same refusal, so the
        # page cannot be used to find out which projects exist.
        project = await _svc.get_readable_by_key(db, key, user)
    except AnonymousAccessDeniedError:
        return refuse_anonymous_web(request)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Project not found")  # noqa: B904

    if anonymous:
        # No people, and no numbers derived from issues this visitor cannot
        # see. The two readable areas are all the navigation there is: linking
        # to the roadmap, time or settings would offer pages that refuse.
        people_count = 0
        members: list[dict] = []
        modules = {
            "issue_tracking": await check_permission(user, project.id, Permission.VIEW_ISSUES, db),
            "wiki": await check_module_permission(db, user, project.id, Permission.VIEW_WIKI),
        }
    else:
        # The overview card shows faces, so its number is people — anyone the
        # project's memberships reach, whether they hold one directly or sit in a
        # group that does. ``list_members`` only ever returns the direct holders,
        # so ``people_count`` is what tells the reader that more of them exist.
        people_count = await _svc.count_people_with_access(db, project)
        members = await _svc.list_members(db, project, limit=10)
        modules = await _svc.get_modules(db, project)
    can_view_time_entries = not anonymous and await check_permission(user, project.id, Permission.VIEW_TIME_ENTRIES, db)
    show_ai_usage = not anonymous and (
        await check_permission(user, project.id, Permission.VIEW_AI_USAGE, db)
        or await check_permission(user, project.id, Permission.LOG_AI_USAGE, db)
    )

    # Fetch subprojects, narrowed to the ones this visitor could open anyway,
    # as the project list does: a project the visitor reaches may hold private
    # children (or, for an anonymous visitor, children not opted in), and
    # naming those would disclose them. Admins reach every project, so the
    # clause is None for them and nothing is filtered.
    sub_stmt = select(Project).where(Project.parent_id == project.id).order_by(Project.name)
    accessible = await _svc.accessible_projects_clause(db, user)
    if accessible is not None:
        sub_stmt = sub_stmt.where(accessible)
    result = await db.execute(sub_stmt)
    subprojects = result.scalars().all()

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/detail.html",
        context={
            "user": user,
            "anonymous": anonymous,
            "anon_can_view_issues": modules.get("issue_tracking", False) if anonymous else False,
            "anon_can_view_wiki": modules.get("wiki", False) if anonymous else False,
            "active_page": "overview",
            "active_project": project,
            "project": project,
            "members": members,
            "people_count": people_count,
            "modules": modules,
            "can_view_time_entries": can_view_time_entries,
            "show_ai_usage": show_ai_usage,
            "subprojects": subprojects,
            "status_label": _STATUS_LABELS.get(project.status, "unknown"),
        },
    )


def _version_sort_for(user: User, requested: str | None = None) -> str:
    """Pick the version sort: an explicit request, else the saved preference, else the default."""
    saved = (user.preferences or {}).get(VERSION_SORT_PREFERENCE)
    return normalize_version_sort(requested) or normalize_version_sort(saved) or VERSION_SORT_DEFAULT


@router.get("/projects/{key}/roadmap/", response_class=HTMLResponse)
async def project_roadmap(
    request: Request,
    user: WebUser,
    project: ProjectByKeyForReader,
    db: AsyncSession = DB_SESSION,
    show: str = Query("open"),
    sort: str | None = Query(None),
) -> Response:
    """Render the project roadmap page.

    Open and locked versions are listed first; closed ("completed") versions
    are hidden unless ``show=all``, and then follow in their own section.
    ``sort`` overrides the viewer's saved version sort for this request.
    """

    version_sort = _version_sort_for(user, sort)
    entries = await _version_svc.roadmap(db, project, user, version_sort)
    active_entries = [e for e in entries if e.version.status != "closed"]
    completed_entries = [e for e in entries if e.version.status == "closed"]
    show_completed = show == "all"

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/roadmap.html",
        context={
            "user": user,
            "active_page": "roadmap",
            "active_project": project,
            "project": project,
            "entries": entries,
            "active_entries": active_entries,
            "completed_entries": completed_entries,
            "completed_count": len(completed_entries),
            "show_completed": show_completed,
            "show": "all" if show_completed else "open",
            "version_sort": version_sort,
        },
    )


@router.get("/projects/{key}/graph/", response_class=HTMLResponse)
async def project_graph(
    request: Request,
    user: WebUser,
    project: ProjectByKeyForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the project's link graph page: its most linked issues and wiki pages, drawn client-side.

    The graph is read from ``/api/v1/projects/{key}/links/``, which filters it for the reader. A reader who
    may see neither the project's issues nor its wiki gets the same 404 as that endpoint.
    """
    from specivo.services.entity_link_nodes import HubReader

    hubs = HubReader(db, user)
    if not (await hubs.issues_readable(project.id) or await hubs.wiki_readable(project.id)):
        raise HTTPException(status_code=404, detail="Not found")
    return get_templates().TemplateResponse(
        request,
        "pages/projects/graph.html",
        context={
            "user": user,
            "active_page": "graph",
            "active_project": project,
            "project": project,
        },
    )


async def _settings_members(db: AsyncSession, project: Project) -> dict[str, Any]:
    """The members tab: membership rows of users then groups, every group for the picker, and the people count."""
    from specivo.services.user_group_service import UserGroupService

    group_svc = UserGroupService()
    # The members tab lists membership *rows*, so both kinds go into one list:
    # user-held rows first, then group-held ones. Each row carries its own
    # ``principal_type``, which is what the template keys and addresses it by.
    user_rows = await _svc.list_members(db, project)
    group_rows = await _svc.list_group_memberships(db, project)

    # Who each group actually covers. This is the tab's reason to exist for
    # anyone auditing access: a person reached only through a group is
    # otherwise invisible on a screen that lists grants, and the group row
    # alone does not say whose access it is.
    covered = await group_svc.list_users_for_groups(db, [row["group_id"] for row in group_rows])
    for row in group_rows:
        row["users"] = covered.get(row["group_id"], [])

    # Every group, for the "add member" picker — the picker offers users and
    # groups in one list. The admin groups API would answer this too, but it
    # is admin-only and this page is open to any project manager, so the list
    # is rendered with the page instead of fetched.
    all_group_rows, _group_total = await group_svc.list_groups(db, limit=500)
    return {
        "members": user_rows + group_rows,
        "all_groups": [{"id": g["id"], "name": g["name"], "user_count": g["user_count"]} for g in all_group_rows],
        # The two numbers this tab has to keep apart: rows granted, and people
        # reached. They are equal until a group is used, and then they are not.
        "people_count": await _svc.count_people_with_access(db, project),
    }


async def _settings_general(db: AsyncSession, project: Project) -> dict[str, Any]:
    """Modules, assignable roles and the projects that may become the parent (not itself or a descendant)."""
    from specivo.models.role import Role

    modules = await _svc.get_modules(db, project)
    roles_result = await db.execute(
        select(Role).where(Role.builtin == 0, Role.assignable.is_(True)).order_by(Role.position)
    )
    roles = [{"id": r.id, "name": r.name} for r in roles_result.scalars().all()]
    all_projects_result = await db.execute(select(Project).where(Project.status == 1).order_by(Project.name))
    own_path = project.path
    available_parents = [
        {"id": p.id, "key": p.key, "name": p.name}
        for p in all_projects_result.scalars().all()
        if p.id != project.id and not p.path.startswith(own_path + ".")
    ]
    return {"modules": modules, "roles": roles, "available_parents": available_parents}


async def _settings_versions(db: AsyncSession, project: Project, user: User) -> dict[str, Any]:
    """The versions tab: roadmap rows with progress and counts (manage_versions is its own permission)."""
    can_manage_versions = user.is_admin or await check_permission(user, project.id, "manage_versions", db)
    version_sort = _version_sort_for(user)
    roadmap_entries = await _version_svc.roadmap(db, project, user, version_sort)
    today = datetime.date.today().isoformat()
    versions_data = []
    for e in roadmap_entries:
        due = e.version.effective_date
        due_str = str(due) if due else ""
        versions_data.append(
            {
                "id": e.version.id,
                "name": e.version.name,
                "description": e.version.description or "",
                "status": e.version.status,
                "due_date": due_str,
                "progress": e.progress_percent,
                "open_count": e.open_count,
                "closed_count": e.closed_count,
                "overdue": bool(due and due_str < today and e.version.status != "closed"),
            }
        )
    return {"versions_data": versions_data, "version_sort": version_sort, "can_manage_versions": can_manage_versions}


async def _settings_metadata(db: AsyncSession, project: Project) -> dict[str, Any]:
    """Metadata presets (all, and the enabled ones) and the project's schemas with their usage counts."""
    from specivo.schemas.metadata_schema import MetadataPresetOut, MetadataSchemaOut
    from specivo.services.metadata_preset_service import MetadataPresetService
    from specivo.services.metadata_schema_service import MetadataSchemaService

    preset_svc = MetadataPresetService()
    schema_svc = MetadataSchemaService()
    all_presets = await preset_svc.list_presets(db)
    presets_data = [MetadataPresetOut.model_validate(p).model_dump(mode="json") for p in all_presets]
    enabled_slugs = await preset_svc.list_enabled(db, project.id)
    schemas_data = []
    for schema in await schema_svc.list_for_project(db, project.id):
        sd = MetadataSchemaOut.model_validate(schema).model_dump(mode="json")
        sd["usage_count"] = await schema_svc.count_usages(db, schema)
        schemas_data.append(sd)
    return {"presets_data": presets_data, "enabled_slugs": enabled_slugs, "schemas_data": schemas_data}


async def _settings_lookups(db: AsyncSession) -> dict[str, Any]:
    """Trackers, statuses and priorities for the scope and recurring-task form dropdowns."""
    from specivo.models.lookups import IssuePriority, IssueStatus, Tracker

    out: dict[str, Any] = {}
    models: tuple[tuple[str, Any], ...] = (
        ("trackers_data", Tracker),
        ("statuses_data", IssueStatus),
        ("priorities_data", IssuePriority),
    )
    for name, model in models:
        rows = await db.execute(select(model).order_by(model.position))
        out[name] = [{"id": r.id, "name": r.name} for r in rows.scalars().all()]
    return out


async def _settings_recurring_and_tags(db: AsyncSession, project: Project, user: User) -> dict[str, Any]:
    """Recurring patterns (reusing the recurring web helpers) and the tag vocabulary with usage counts."""
    from specivo.services.recurring_pattern_service import RecurringPatternService
    from specivo.web.pages.recurring import _pattern_summary

    recurring_patterns = await RecurringPatternService().list_for_project(db, project, user)
    can_manage_recurring = user.is_admin or await check_permission(user, project.id, "manage_recurring_tasks", db)
    # Create/edit/delete of tags is gated on manage_project.
    can_manage_tags = user.is_admin or await check_permission(user, project.id, "manage_project", db)
    tags_data = [
        {
            "id": tag.id,
            "name": tag.name,
            "color": tag.color,
            "issue_count": issue_count,
            "wiki_count": wiki_count,
        }
        for tag, issue_count, wiki_count in await _tag_svc.list_with_usage(db, project.id, user)
    ]
    return {
        "recurring_patterns_data": [_pattern_summary(p) for p in recurring_patterns],
        "can_manage_recurring": can_manage_recurring,
        "tags_data": tags_data,
        "can_manage_tags": can_manage_tags,
    }


async def _settings_search(db: AsyncSession, project: Project, user: User) -> dict[str, Any]:
    """Search indexing (FTS): per-project analyzer language with inherit.

    The Alpine component fetches fresh state (running job, last result, etc.)
    on init; these values only seed the initial render.
    """
    from specivo.core.config import _ALLOWED_FTS_LANGUAGES
    from specivo.services.settings_service import SettingsService
    from specivo.tasks.search import reindex_needed_key

    can_manage_search = user.is_admin or await check_permission(user, project.id, "manage_project", db)
    fts_settings = SettingsService()
    fts_instance_default = await fts_settings.get(db, "search_fts_language", "english")
    fts_reindex_needed = (await fts_settings.get(db, reindex_needed_key(project.id))) == "1"
    return {
        "fts_language": project.fts_language,
        "fts_instance_default": fts_instance_default,
        "fts_allowed": sorted(_ALLOWED_FTS_LANGUAGES),
        "fts_reindex_needed": fts_reindex_needed,
        "can_manage_search": can_manage_search,
    }


async def _settings_integrations(db: AsyncSession, project: Project, user: User) -> dict[str, Any]:
    """Outgoing webhooks, repository integrations, merge automation roles and the branch name format.

    The page already requires manage_project, which is what every webhook
    and repository route asks for; secrets are never sent to the page.
    """
    from specivo.hooks.providers import PROVIDER_NAMES
    from specivo.models.role import ROLE_SYSTEM_KEY_ISSUE_MIRROR, Role
    from specivo.schemas.webhook import SUBSCRIBABLE_EVENTS, WebhookOut
    from specivo.services.branch_name import BranchNameSettings
    from specivo.services.issue_mirror.page_data import page_data as mirror_page_data
    from specivo.services.issue_mirror.status import mirror_status_for
    from specivo.services.repository_service import (
        RepositoryIntegrationService,
        automation_role,
        git_role_id,
        integration_out,
    )
    from specivo.services.webhook_service import WebhookService

    webhooks_data = [
        WebhookOut.model_validate(w).model_dump(mode="json")
        for w in await WebhookService().list_for_project(db, project.id)
    ]
    project_git_role_id = await git_role_id(db, project.id)
    integrations = await RepositoryIntegrationService().list_for_project(db, project.id)
    statuses = await mirror_status_for(db, [i.id for i in integrations], user)
    repositories_data = [
        integration_out(i, project_git_role_id, mirror_status=statuses.get(i.id)).model_dump(mode="json")
        for i in integrations
    ]
    # Roles $git may hold for merge automation: every ordinary role, the
    # unassignable Automation role included (it is the default), but not Issue mirror.
    automation_roles_result = await db.execute(
        select(Role)
        .where(Role.builtin == 0, Role.system_key.is_distinct_from(ROLE_SYSTEM_KEY_ISSUE_MIRROR))
        .order_by(Role.position, Role.id)
    )
    automation_roles = [{"id": r.id, "name": r.name} for r in automation_roles_result.scalars().all()]
    default_automation_role = await automation_role(db)
    can_manage_members = await check_permission(user, project.id, Permission.MANAGE_MEMBERS, db)
    branch_settings = BranchNameSettings.from_project_settings(project.settings)
    return {
        "webhooks_data": webhooks_data,
        "webhook_events": [e.value for e in SUBSCRIBABLE_EVENTS],
        "automation_roles": automation_roles,
        "default_automation_role_id": default_automation_role.id if default_automation_role else None,
        "can_manage_members": can_manage_members,
        "branch_name_data": {
            "format": branch_settings.format,
            "types": dict(branch_settings.types),
            "default_type": branch_settings.default_type,
        },
        "repositories_data": repositories_data,
        "repository_providers": list(PROVIDER_NAMES),
        **await mirror_page_data(db, integrations, user),
    }


async def _settings_instance_switches(db: AsyncSession, project: Project, user: User) -> dict[str, Any]:
    """Anonymous access and similar issues for the instance; reporting currency, graph keys and payer default."""
    from specivo.core.ai_billing import project_payer_default
    from specivo.core.i18n import get_locale
    from specivo.core.money import currency_display_name
    from specivo.models.setting import Setting
    from specivo.schemas.knowledge_health import typed_link_hints_enabled
    from specivo.services.anonymous_access_service import is_anonymous_access_enabled
    from specivo.services.currency_service import CurrencyService
    from specivo.services.entity_link_nodes import graph_metadata_keys
    from specivo.services.entity_link_people import people_edge_values
    from specivo.services.provenance import agent_confirm_allowed
    from specivo.services.similar_issues import (
        SIMILAR_ISSUES_SETTING_KEY,
        instance_setting_enabled,
        project_setting_enabled,
    )

    # The admin-only anonymous access card says whether the instance switch is
    # on. Only read for admins, the only users who see that card.
    anonymous_access_enabled = user.is_admin and await is_anonymous_access_enabled(db)
    similar_issues_instance = instance_setting_enabled(
        await db.scalar(select(Setting.value).where(Setting.key == SIMILAR_ISSUES_SETTING_KEY))
    )
    # Reporting currency override: enabled currencies, plus the project's
    # current one if it was disabled since, with names in the reader's language.
    currency_svc = CurrencyService()
    locale = get_locale()
    currency_choices = [
        {"code": c.code, "name": currency_display_name(c.code, locale, fallback=c.name)}
        for c in await currency_svc.list_currencies(db, active_only=True, include=project.reporting_currency_code)
    ]
    return {
        "anonymous_access_enabled": anonymous_access_enabled,
        "similar_issues": project_setting_enabled(project.settings),
        "typed_link_hints": typed_link_hints_enabled(project.settings),
        "similar_issues_instance": similar_issues_instance,
        "graph_metadata_keys": list(graph_metadata_keys(project.settings)),
        "ai_agent_confirm": agent_confirm_allowed(project.settings),
        "graph_people_edges": list(people_edge_values(project.settings)),
        "similar_links_cross_project": project_opted_in(project.settings),
        "similar_links_method": suggestion_mode(project.settings),
        "similar_links_keyword_threshold": keyword_threshold(project.settings),
        "currency_choices": currency_choices,
        "instance_reporting_currency": await currency_svc.get_instance_reporting_currency(db),
        "ai_usage_payer_default": project_payer_default(project.settings),
        "concept_extraction": await _concept_extraction_status(db, project, user),
    }


async def _settings_speech(db: AsyncSession, project: Project) -> dict[str, Any]:
    """The Meetings tab's speech service section: only with the meetings module and an instance connection on."""
    from specivo.services.permission_service import is_module_enabled
    from specivo.services.speech.project_settings import page_state

    if not await is_module_enabled(db, project.id, "meetings"):
        return {"speech_settings": None}
    return {"speech_settings": await page_state(db, project)}


async def _concept_extraction_status(db: AsyncSession, project: Project, user: User) -> dict[str, Any]:
    """The concept extraction card's data, JSON-safe (the last run as UTC text)."""
    from specivo.services.concept_extraction import project_status

    data = await project_status(db, project, full_url=user.is_admin)
    if data["provider"] is not None:
        data["provider"] = {k: v for k, v in data["provider"].items() if k != "updated_at"}
    last = data["last_extracted_at"]
    data["last_extracted_at"] = last.strftime("%Y-%m-%d %H:%M UTC") if last is not None else None
    return data


@router.get("/projects/{key}/settings/", response_class=HTMLResponse)
async def project_settings(
    request: Request,
    user: WebUser,
    project: ProjectByKeyForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render project settings page (admin only)."""

    if not user.is_admin and not await check_permission(user, project.id, "manage_project", db):
        raise HTTPException(status_code=403, detail="Permission denied")

    from specivo.services.knowledge_health import settings_of

    # Each section reads in the order the page has always read them.
    members = await _settings_members(db, project)
    general = await _settings_general(db, project)
    versions = await _settings_versions(db, project, user)
    metadata = await _settings_metadata(db, project)
    lookups = await _settings_lookups(db)
    recurring_and_tags = await _settings_recurring_and_tags(db, project, user)
    search = await _settings_search(db, project, user)
    integrations = await _settings_integrations(db, project, user)
    switches = await _settings_instance_switches(db, project, user)
    speech = await _settings_speech(db, project)
    reply_mail = await reply_by_email_context(db, project)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/settings.html",
        context={
            "user": user,
            "active_page": "settings",
            "knowledge_health": settings_of(project),
            "active_project": project,
            "project": project,
            **search,
            **members,
            **general,
            **versions,
            "status_label": _STATUS_LABELS.get(project.status, "unknown"),
            **metadata,
            **lookups,
            **recurring_and_tags,
            "computed_metadata": computed_values(project.settings),
            **switches,
            **integrations,
            **speech,
            **reply_mail,
        },
    )


@router.get("/projects/{key}/versions/{version_id}/", response_class=HTMLResponse)
async def version_detail(
    key: str,
    version_id: int,
    request: Request,
    user: WebUser,
    project: ProjectByKeyForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the version detail page with issues, progress, time stats and the release's AI spend."""
    from specivo.core.exceptions import NotFoundError
    from specivo.web.pages.ai_spend_card import ai_spend_card

    try:
        version = await _version_svc.get_by_id(db, version_id)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Version not found")  # noqa: B904

    # Verify version belongs to this project
    if version.project_id != project.id:
        raise HTTPException(status_code=404, detail="Version not found")

    # Load roadmap entry for progress/counts
    roadmap_entries = await _version_svc.roadmap(db, project, user)
    roadmap_entry = next((e for e in roadmap_entries if e.version.id == version.id), None)

    open_count = roadmap_entry.open_count if roadmap_entry else 0
    closed_count = roadmap_entry.closed_count if roadmap_entry else 0
    total_count = roadmap_entry.total if roadmap_entry else 0
    progress_percent = roadmap_entry.progress_percent if roadmap_entry else 0

    # Load issues assigned to this version (all statuses)
    version_page = await _issue_svc.list_issues(
        db,
        project_id=project.id,
        filters={"status": "all", "version_id": version.id},
        sort="priority_id:desc,updated_at:desc",
        offset=0,
        limit=500,
        user=user,
    )
    issues = version_page.items

    # Build JSON-serializable issue list for Alpine.js
    issues_json = []
    for issue in issues:
        status_name = issue.status.name if issue.status else "Unknown"
        is_closed = issue.status.is_closed if issue.status else False
        tracker_name = issue.tracker.name if issue.tracker else "Unknown"
        priority_name = issue.priority.name if issue.priority else "Normal"
        assignee_name = ""
        assignee_avatar_url = ""
        if issue.assigned_to:
            assignee_name = issue.assigned_to.display_name or issue.assigned_to.login
            assignee_avatar_url = issue.assigned_to.avatar_url or ""

        issues_json.append(
            {
                "key": issue.display_key,
                "url": f"/issue/{issue.display_key}/",
                "subject": issue.subject,
                "tracker": tracker_name,
                "tracker_class": tracker_name.lower().replace(" ", "-"),
                "status": status_name,
                "status_class": status_name.lower().replace(" ", "-"),
                "priority": priority_name.lower().replace(" ", "-"),
                "assignee": assignee_name,
                "assignee_avatar_url": assignee_avatar_url,
                "is_open": not is_closed,
            }
        )

    # Aggregate time logged and estimated hours for this version's issues
    issue_ids = [issue.id for issue in issues]
    time_logged = HoursSplit()
    estimated_hours = Decimal(0)

    can_view_time_entries = await check_permission(user, project.id, Permission.VIEW_TIME_ENTRIES, db)

    if issue_ids:
        # Sum the time entries on these issues that the user may read
        if can_view_time_entries:
            time_logged = await _time_svc.sum_hours_for_issues(db, issue_ids, project, user)

        # Sum estimated hours from issues
        est_result = await db.execute(
            select(func.coalesce(func.sum(Issue.estimated_hours), 0)).where(Issue.id.in_(issue_ids))
        )
        estimated_hours = Decimal(str(est_result.scalar_one()))

    # Due date countdown
    today = datetime.date.today()
    due_date = version.effective_date
    days_diff = None
    due_class = "due-ok"
    if due_date:
        days_diff = (due_date - today).days
        if days_diff < 0:
            due_class = "due-overdue"
        elif days_diff <= 7:
            due_class = "due-soon"

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/version_detail.html",
        context={
            "user": user,
            "active_page": "roadmap",
            "active_project": project,
            "project": project,
            "version": version,
            "open_count": open_count,
            "closed_count": closed_count,
            "total_count": total_count,
            "progress_percent": progress_percent,
            "issues_json": issues_json,
            "time_logged": float(time_logged.people),
            "agent_time_logged": float(time_logged.agents),
            "can_view_time_entries": can_view_time_entries,
            "estimated_hours": float(estimated_hours),
            "ai_spend": await ai_spend_card(db, user, project, "version", version.id),
            "days_diff": days_diff,
            "due_class": due_class,
        },
    )
