"""Web issue pages: list, detail, create/edit forms."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.lookup_cache import get_lookups as _get_cached_lookups
from specivo.models.version import Version
from specivo.services import decision_detail, evidence_trail, issue_read_rule, search_impressions
from specivo.services.activity_lookups import activity_lookup_maps, metadata_value_names
from specivo.services.attachment_service import AttachmentService
from specivo.services.computed_metadata_service import merge_computed
from specivo.services.entity_link_types import ISSUE
from specivo.services.issue_list_filters import (
    ISSUE_LIST_VIEW_PREFERENCE,
    ISSUE_LIST_VIEWS,
    ME,
    NO_VALUE,
    issue_list_view_for,
    list_query_string,
    saved_filter_params,
)
from specivo.services.issue_mirror.links import mirror_link_for_issue
from specivo.services.issue_service import IssueService
from specivo.services.issue_source_ref_service import imported_from, is_plain_number, visible_issue_keys
from specivo.services.journal_service import JournalService
from specivo.services.notification_service import NotificationService
from specivo.services.permission_service import Permission, check_module_permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.reaction_service import ReactionService
from specivo.services.relation_service import RelationService
from specivo.services.saved_filter_service import SavedFilterService
from specivo.services.tag_service import TagService
from specivo.services.time_entry_service import TimeEntryService
from specivo.services.user_preferences import set_preference_key
from specivo.services.version_service import picker_order
from specivo.services.wiki_link_keys import resolve_wiki_link_keys
from specivo.services.workflow_service import WORKFLOW_CODES
from specivo.web.boards import (
    IssueListQuery,
    board_context,
    board_moves,
    live_config,
    live_query,
    parse_lane_pages,
    project_board_empty,
    project_lane_path,
)
from specivo.web.comment_files import comment_files_context
from specivo.web.deps import (
    IssueForReader,
    ProjectForReader,
    WebUser,
    get_templates,
    get_web_reader,
    header_notifications_read,
    header_notifications_unread,
    readable_issue,
    redirect_to,
    refuse_anonymous_web,
)
from specivo.web.deps import get_active_sprint_id as _get_active_sprint_id
from specivo.web.issue_activity import activity_window
from specivo.web.issue_schedule import bulk_dates_for, schedule_notice_context
from specivo.web.live_issue import live_issue_config
from specivo.web.pages.ai_issue_usage import can_open_ai_usage
from specivo.web.pages.issue_agents import can_view_agents
from specivo.web.pagination import LIST_PAGING, Paging
from specivo.web.project_navigation import load_project_navigation
from specivo.web.thread_tree import build_thread_tree

if TYPE_CHECKING:
    from specivo.models.issue import Issue
    from specivo.models.journal import JournalDetail
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-issues"], include_in_schema=False)
# Short-URL router: /issue/{issue_ref}/ (canonical)
short_router = APIRouter(tags=["web-issues-short"], include_in_schema=False)

_attachment_svc = AttachmentService()
_issue_svc = IssueService()
_time_svc = TimeEntryService()
_journal_svc = JournalService()
_notification_svc = NotificationService()
_project_svc = ProjectService()
_reaction_svc = ReactionService()
_relation_svc = RelationService()
_saved_filter_svc = SavedFilterService()
_tag_svc = TagService()


def _tags_to_dicts(tags: list) -> list[dict]:
    """Serialize Tag ORM objects to plain dicts for templates / x-data injection."""
    return [{"id": t.id, "name": t.name, "color": t.color} for t in tags]


async def _resolve_issue_project_for_reader(
    db: AsyncSession,
    issue_ref: str,
    user: User,
) -> tuple | None:
    """Resolve ``(project, issue)`` for a reader, refusing anonymous uniformly.

    Returns ``None`` when an anonymous visitor may not see the issue, whatever
    the reason: the reference names nothing, it names an issue in a project
    they cannot read, or it names a private issue in a project they can. The
    caller turns all three into the one refusal every page produces, so the
    URL cannot be used to find out which issues exist.

    Signed-in users are untouched and keep the 404 ``readable_issue``
    (``specivo.web.deps``) raises.
    """
    if not user.is_anonymous:
        return await readable_issue(db, user, issue_ref)

    from specivo.core.exceptions import AnonymousAccessDeniedError

    try:
        issue = await _issue_svc.get_by_display_key_with_relations(db, issue_ref, user=user)
        project = await _project_svc.get_readable_by_key(db, issue.project_key, user)
    except NotFoundError, AnonymousAccessDeniedError:
        return None
    return project, issue


def _retired_ref_redirect(request: Request, issue_ref: str, issue: Issue, suffix: str = "") -> Response | None:
    """Redirect a retired ``KEY-N`` (project renamed, issue moved) to the issue's current URL.

    Only called once the issue is resolved and visible, so it tells the
    reader nothing a 404 would not. The query string is kept.
    """
    current = issue.display_key
    if "-" not in issue_ref or issue_ref.upper() == current:
        return None
    url = f"/issue/{current}/{suffix}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    return redirect_to(url, status_code=302)


async def _get_lookups(db: AsyncSession) -> dict:
    """Load trackers, statuses, priorities, activities for dropdown options.

    Backed by a process-local cache (see specivo.core.lookup_cache).
    """
    cached = await _get_cached_lookups(db)
    return {
        "trackers": cached.trackers,
        "statuses": cached.statuses,
        "priorities": cached.priorities,
        "activities": cached.activities,
    }


def person_chip(person: User, label: str | None = None) -> dict:
    """Chip data for a person: label plus what the avatar macro needs."""
    return {
        "label": label or person.display_name or person.login,
        "login": person.login,
        "display_name": person.display_name,
        "avatar_url": person.avatar_url or "",
        "avatar_color": str((person.preferences or {}).get("avatar_color") or ""),
    }


async def _filter_chips(db: AsyncSession, project: Project, user: User, params: dict[str, str]) -> dict[str, dict]:
    """Server-rendered labels for the assignee, tag and release filter chips.

    A value names something only when the reader may see it: an id of a person,
    tag or version they cannot see gets a generic label, so the chip never
    tells more than the list does.
    """
    from specivo.models.tag import Tag
    from specivo.models.user import User as UserModel
    from specivo.services.anonymous_user_service import real_users_clause
    from specivo.services.user_listing import visible_users_clause
    from specivo.services.version_service import VersionService

    chips: dict[str, dict] = {}

    assignee = params.get("assigned_to_id", "")
    if assignee == NO_VALUE:
        chips["assigned_to_id"] = {"label": _("Unassigned")}
    elif assignee == ME:
        chips["assigned_to_id"] = person_chip(user, _("Me"))
    elif assignee:
        stmt = select(UserModel).where(UserModel.id == int(assignee), real_users_clause())
        visible = await visible_users_clause(db, user)
        if visible is not None:
            stmt = stmt.where(visible)
        person = (await db.execute(stmt)).scalar_one_or_none()
        chips["assigned_to_id"] = person_chip(person) if person else {"label": _("Unknown person")}

    tag_value = params.get("tag_id", "")
    if tag_value:
        tag = (
            await db.execute(select(Tag).where(Tag.id == int(tag_value), Tag.project_id == project.id))
        ).scalar_one_or_none()
        chips["tag_id"] = {"label": tag.name, "color": tag.color or ""} if tag else {"label": _("Unknown tag")}

    version_value = params.get("fixed_version_id", "")
    if version_value == NO_VALUE:
        chips["fixed_version_id"] = {"label": _("No release")}
    elif version_value:
        version = await VersionService().get_visible(db, project, user, int(version_value))
        chips["fixed_version_id"] = {"label": version.name} if version else {"label": _("Unknown release")}

    base = f"/projects/{project.key}/issues/"
    for name, chip in chips.items():
        chip["value"] = params[name]
        query = list_query_string(params, drop=(name,))
        chip["clear_url"] = f"{base}?{query}" if query else base
    return chips


async def _switch_issue_list_view(request: Request, db: AsyncSession, user: User, view: str) -> Response:
    """Save *view* as a signed-in reader's issue list view; redirect to the URL with just that ``view``.

    The form that sends ``view_set`` also carries the current ``view``, so the
    redirect drops every ``view`` and ``view_set`` and writes the chosen one
    once. The page number is dropped too: it belongs to the view being left.
    """
    # A link or image on another site may switch the view, never the saved choice.
    cross_site = request.headers.get("sec-fetch-site") == "cross-site"
    if not user.is_anonymous and not cross_site and (user.preferences or {}).get(ISSUE_LIST_VIEW_PREFERENCE) != view:
        await set_preference_key(db, user, ISSUE_LIST_VIEW_PREFERENCE, view)
    pairs = [(k, v) for k, v in request.query_params.multi_items() if k not in ("view", "view_set", "page")]
    pairs.append(("view", view))
    return redirect_to(f"{request.url.path}?{urlencode(pairs)}", status_code=303)


@router.get("/projects/{project_key}/issues/", response_class=HTMLResponse)
async def issues_list(  # noqa: PLR0913
    project_key: str,
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
    status: str = Query("open"),
    tracker_id: str = Query(""),
    assigned_to_id: str = Query(""),
    priority_id: str = Query(""),
    tag_id: str = Query(""),
    fixed_version_id: str = Query(""),
    sort: str = Query("created_at:desc"),
    paging: Paging = Depends(LIST_PAGING),
    view: str | None = Query(None),
    view_set: str | None = Query(None),
    board_per_col: int = Query(10, ge=5, le=50),
    lanes: str = Query(""),
) -> Response:
    """Render the issue list page for a project (list and board views).

    The view is ``view`` from the URL, else the reader's saved choice, else
    List. The List/Board buttons send ``view_set``: the choice is saved for a
    signed-in reader and the browser is sent to the same URL with that one
    ``view`` and no ``view_set``. Opening a link with ``view`` saves nothing.
    """

    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)
    anonymous = user.is_anonymous

    from specivo.core.exceptions import AnonymousAccessDeniedError

    try:
        project = await _project_svc.get_readable_by_key(db, project_key, user)
    except AnonymousAccessDeniedError:
        return refuse_anonymous_web(request)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Project not found")  # noqa: B904
    await issue_read_rule.require_module(db, project.id)

    anon_can_view_wiki = False
    if anonymous:
        # Reaching the project is not enough. A project opted in to the wiki
        # alone refuses issue pages outright: rendering an empty list would
        # confirm both that the project exists and that it is open to
        # anonymous visitors.
        if not await check_permission(user, project.id, Permission.VIEW_ISSUES, db):
            return refuse_anonymous_web(request)
        anon_can_view_wiki = await check_module_permission(db, user, project.id, Permission.VIEW_WIKI)

    if view_set in ISSUE_LIST_VIEWS:
        return await _switch_issue_list_view(request, db, user, view_set)
    view = issue_list_view_for(user, view)
    query = IssueListQuery(
        status=status,
        tracker_id=tracker_id,
        assigned_to_id=assigned_to_id,
        priority_id=priority_id,
        tag_id=tag_id,
        fixed_version_id=fixed_version_id,
        sort=sort,
        per_page=paging.per_page,
        view=view,
        board_per_col=board_per_col,
    )
    params = query.params()
    filters = query.filters(user)

    issues: list[Issue] = []
    total = 0
    total_label = None
    if view != "board":
        page = await _issue_svc.list_issues(
            db,
            project_id=project.id,
            filters=filters,
            sort=sort,
            offset=paging.offset,
            limit=paging.limit,
            user=user,
        )
        # Past the count cap the total is one row past it: the pager offers the next page and the label says "N+".
        issues, total, total_label = page.items, page.total, page.lower_bound_label

    lookups = await _get_lookups(db)

    if anonymous:
        # A saved filter belongs to the person who created it; the assignee
        # filter names people; the tag vocabulary and the releases are project
        # configuration. None of them is part of what a project opts in to, and
        # their suggestions come from endpoints an anonymous visitor cannot call.
        saved_filters: list = []
        chips: dict[str, dict] = {}
        has_tags = False
    else:
        saved_filters = []
        # A saved filter holds no view, so its tab is active in either view.
        current_query = list_query_string(params, drop=("view", "board_per_col"))
        for sf in await _saved_filter_svc.list_for_project(db, user, project.id):
            sf_query = list_query_string(saved_filter_params(sf.filter_definition), drop=("view", "board_per_col"))
            saved_filters.append({"name": sf.name, "query_string": sf_query, "active": sf_query == current_query})
        chips = await _filter_chips(db, project, user, params)
        # Suggestions are fetched while typing; the page only needs to know
        # whether the project has any tags to offer the filter at all.
        from specivo.models.tag import Tag

        has_tags = (
            bool((await db.execute(select(Tag.id).where(Tag.project_id == project.id).limit(1))).scalar_one_or_none())
            or "tag_id" in chips
        )

    board: dict[str, Any] = {}
    if view == "board":
        # Each lane loads its first page; its pager fetches the others in place. An
        # anonymous reader may open no partial, so their lane links reload the page with ``lanes``.
        board_lanes = await _issue_svc.board_lanes(
            db,
            project.id,
            filters,
            sort,
            user,
            per_lane=board_per_col,
            lane_pages=parse_lane_pages(lanes) if anonymous else None,
        )
        board = {
            **board_context(
                lanes=board_lanes,
                statuses=lookups["statuses"],
                board_per_col=board_per_col,
                lane_path=project_lane_path(project.key),
                query=live_query(request.query_params),
                page_path=f"/projects/{project.key}/issues/" if anonymous else None,
                moves=await board_moves(db, user, project.id, board_lanes),
            ),
            **project_board_empty(anonymous),
            "live": live_config(
                user,
                project_key=project.key,
                fragment_path=f"/partials/projects/{project.key}/issues/board/",
                query=live_query(request.query_params),
            ),
        }

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/list.html",
        context={
            "user": user,
            "anonymous": anonymous,
            "anon_can_view_issues": anonymous,
            "anon_can_view_wiki": anon_can_view_wiki,
            "active_page": "issues",
            "active_project": project,
            "project": project,
            "issues": issues,
            "total": total,
            "total_label": total_label,
            "saved_filters": saved_filters,
            "filter_chips": chips,
            "has_tags": has_tags,
            # Pagination keeps the filters and the view (never the page or its size).
            "list_query": list_query_string(params, drop=("per_page", "board_per_col")),
            # Row checkboxes and the date form, for a reader who may edit issues (list view only).
            "bulk_dates": await bulk_dates_for(db, user, project.id, list_view=view != "board"),
            "paging": paging,
            "sort": sort,
            "view": view,
            "board_per_col": board_per_col,
            "filters": filters,
            # The sidebar turns this into a "Current Sprint" link, which is not
            # a page an anonymous visitor can open.
            "active_sprint_id": None if anonymous else await _get_active_sprint_id(db, project.id),
            **lookups,
            **board,
        },
    )


@router.get("/projects/{project_key}/issues/new/", response_class=HTMLResponse)
async def issue_create_form(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the issue creation form."""
    await issue_read_rule.require_module(db, project.id)
    # The form saves through the API, which needs add_issues: without it the
    # visitor would fill in a form that cannot be saved.
    if not await check_permission(user, project.id, Permission.ADD_ISSUES, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    lookups = await _get_lookups(db)
    members = await _project_svc.list_members(db, project)
    versions_result = await db.execute(select(Version).where(Version.project_id == project.id))
    # The target version select lists versions as every picker does.
    versions = picker_order(versions_result.scalars().all())

    # Load metadata schemas for this project
    from specivo.schemas.metadata_schema import MetadataSchemaOut
    from specivo.services.metadata_schema_service import MetadataSchemaService

    schema_svc = MetadataSchemaService()
    metadata_schemas = await schema_svc.list_for_project(db, project.id)
    metadata_schemas_data = [MetadataSchemaOut.model_validate(s).model_dump(mode="json") for s in metadata_schemas]
    can_manage_relations = await check_permission(user, project.id, Permission.MANAGE_ISSUE_RELATIONS, db)
    can_set_private = await check_permission(user, project.id, Permission.SET_ISSUES_PRIVATE, db)
    # Similar-issue suggestions need add_issues, as the endpoint does.
    from specivo.services.similar_issue_service import SimilarIssueService

    similar_issues_enabled = await check_permission(
        user, project.id, Permission.ADD_ISSUES, db
    ) and await SimilarIssueService().is_enabled(db, project)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/form.html",
        context={
            "user": user,
            "active_page": "issues",
            "active_project": project,
            "project": project,
            "issue": None,
            "mode": "create",
            "can_manage_relations": can_manage_relations,
            "can_set_private": can_set_private,
            "similar_issues_enabled": similar_issues_enabled,
            "members": members,
            "versions": versions,
            "metadata_schemas_data": metadata_schemas_data,
            **lookups,
        },
    )


@short_router.get("/imported/{system}/{ref:path}/", response_class=HTMLResponse)
async def imported_issue_redirect(
    system: str,
    ref: str,
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Send a number from the old tracker to the issue it became.

    Among the issues this reader may see: one goes to that issue, several to a
    search for the number. None answers as ``/issue/{issue_ref}/`` does for a
    missing issue, whatever the reason, so the URL cannot probe which numbers
    exist: a 404 when signed in, the one refusal for anybody else. The targets
    are local paths built from display keys, never from what was typed.
    """
    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)

    keys = await visible_issue_keys(db, user, system, ref)
    if len(keys) > 1:
        query = f"{system.lower()} #{ref}" if is_plain_number(ref) else ref
        return redirect_to(f"/search/?{urlencode({'q': query})}", status_code=302)
    if not keys:
        if user.is_anonymous:
            return refuse_anonymous_web(request)
        raise HTTPException(status_code=404, detail="Issue not found")
    # The page's own check, so the redirect never promises a page it would refuse.
    resolved = await _resolve_issue_project_for_reader(db, keys[0], user)
    if resolved is None:
        return refuse_anonymous_web(request)
    _, issue = resolved
    return redirect_to(f"/issue/{issue.display_key}/", status_code=302)


async def _issue_page_permissions(db: AsyncSession, user: User, project: Project) -> dict[str, bool]:
    """What the reader may do on the issue page, as template flags (all off for an anonymous visitor)."""
    anonymous = user.is_anonymous
    anon_can_view_wiki = False
    if anonymous:
        anon_can_view_wiki = await check_module_permission(db, user, project.id, Permission.VIEW_WIKI)
    # Relation controls are shown only to readers the relations API would accept.
    can_manage_relations = not anonymous and await check_permission(
        user, project.id, Permission.MANAGE_ISSUE_RELATIONS, db
    )
    # The time tab lists entries only with view_time_entries, and offers the
    # log-time form only with log_time, as the time entries API requires.
    can_view_time_entries = not anonymous and await check_permission(user, project.id, Permission.VIEW_TIME_ENTRIES, db)
    can_log_time = not anonymous and await check_permission(user, project.id, Permission.LOG_TIME, db)
    # The tag field writes through the tags API, which requires edit_issues;
    # without it the sidebar lists the tags read-only.
    can_tag_issue = not anonymous and await check_permission(user, project.id, Permission.EDIT_ISSUES, db)
    # The AI usage tab is loaded when opened (/partials/issues/{key}/ai-usage/);
    # it is offered to those who may view or log AI usage in the project.
    # The Time tab's agent time block (/partials/issues/{key}/agent-time/) has the same gate.
    show_ai_usage_tab = await can_open_ai_usage(db, user, project)
    # The Agents tab (/partials/issues/{key}/agents/) shows agent sessions'
    # audit rows, so it needs manage_project, as the agent session pages do.
    show_agents_tab = not anonymous and await can_view_agents(db, user, project)
    return {
        "anon_can_view_wiki": anon_can_view_wiki,
        "can_manage_relations": can_manage_relations,
        "can_view_time_entries": can_view_time_entries,
        "can_log_time": can_log_time,
        "can_tag_issue": can_tag_issue,
        # The same check: the date fields (and the rest of the sidebar's editors) need edit_issues.
        "can_edit_issue": can_tag_issue,
        "show_ai_usage_tab": show_ai_usage_tab,
        "show_agents_tab": show_agents_tab,
    }


async def _issue_sidebar(db: AsyncSession, user: User, project: Project, issue: Issue) -> dict[str, Any]:
    """Members, the sprint, schemas, watchers and tags of the sidebar.

    Everything an anonymous visitor cannot see is not loaded at all, rather
    than loaded and hidden in the template: members and watchers name people,
    and metadata schemas are project configuration. Time entries and
    attachments are not loaded here: their tabs load them when opened.
    """
    from specivo.services.metadata_schema_service import MetadataSchemaService
    from specivo.services.watcher_service import WatcherService

    if user.is_anonymous:
        return {
            "members": [],
            "current_sprint": None,
            "issue_schemas": [],
            "watchers": [],
            "issue_tags": [],
        }
    members = await _project_svc.list_members(db, project)
    # The issue's sprint (pinned in the sidebar's sprint autocomplete) was
    # loaded with the issue. Versions and sprints are not prefetched: the
    # sidebar searches /api/v1/projects/{key}/versions/search/ and
    # /sprints/search/ as the user types.
    issue_schemas = await MetadataSchemaService().list_for_project(db, project.id)
    return {
        "members": members,
        "current_sprint": issue.sprint if issue.sprint_id is not None else None,
        "issue_schemas": issue_schemas,
        "watchers": await WatcherService().list_watchers(db, issue, viewer=user),
        "issue_tags": _tags_to_dicts(await _tag_svc.tags_for_issue(db, issue.id)),
    }


def _last_activity_at(issue: Issue, newest_journal_at: Any) -> Any:
    """The most recent of the issue's update and its last journal."""
    last_activity_at = issue.updated_at
    if newest_journal_at and (not last_activity_at or newest_journal_at > last_activity_at):
        last_activity_at = newest_journal_at
    return last_activity_at


async def _member_controls(
    db: AsyncSession, user: User, issue: Issue, journals: list[Any], issue_schemas: list[Any]
) -> dict[str, Any]:
    """Reactions and the issue's metadata schemas: neither for an anonymous visitor.

    The Move card's project field searches the projects as the user types
    (``GET /api/v1/projects/?q=``), so no project list is loaded here.
    """
    from specivo.schemas.metadata_schema import MetadataSchemaOut

    if user.is_anonymous:
        # Reactions are a control, not content: rendering the row would offer
        # a button that cannot be pressed.
        return {"reactions_by_journal": {}, "metadata_schemas_data": []}
    # Load emoji reactions for the journals on the page
    journal_ids = [j.id for j in journals]
    reactions_by_journal_raw = await _reaction_svc.list_reactions_bulk(db, journal_ids, user.id) if journal_ids else {}
    reactions_by_journal = {
        jid: [{"emoji": r.emoji, "count": r.count, "reacted_by_me": r.reacted_by_me} for r in groups]
        for jid, groups in reactions_by_journal_raw.items()
    }
    # Filter to applicable schemas (project-wide + issue's tracker)
    applicable_schemas = [s for s in issue_schemas if s.tracker_id is None or s.tracker_id == issue.tracker_id]
    metadata_schemas_data = [MetadataSchemaOut.model_validate(s).model_dump(mode="json") for s in applicable_schemas]
    return {
        "reactions_by_journal": reactions_by_journal,
        "metadata_schemas_data": metadata_schemas_data,
    }


async def _issue_development(db: AsyncSession, user: User, project: Project, issue: Issue) -> dict[str, Any]:
    """Branch name and who may edit development links. Neither is shown to a visitor without an account:
    commit authors and forge logins are not theirs to read.

    The Development tab's body is not built here: the tab loads it when opened
    (``/partials/issues/{key}/development/``); the page only needs its count.
    """
    from specivo.web.issue_development import can_edit_development, development_context

    if user.is_anonymous:
        return {"branch_name": None, **development_context(None, can_edit=False)}
    from specivo.services.branch_name import BranchNameSettings, make_branch_name

    branch_name = make_branch_name(
        BranchNameSettings.from_project_settings(project.settings),
        tracker_name=issue.tracker.name if issue.tracker else "",
        display_key=issue.display_key,
        subject=issue.subject,
    )
    can_edit_dev = await can_edit_development(db, user, project.id)
    return {"branch_name": branch_name, **development_context(None, can_edit=can_edit_dev)}


@short_router.get("/issue/{issue_ref}/", response_class=HTMLResponse)
async def issue_detail(
    issue_ref: str,
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    activity_page: int | None = Query(None, ge=1),
    move_error: bool = Query(False),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the issue detail page.

    The tabs' contents load when a tab is opened (or straight away when the
    address names it): the page reads only what is on screen and one query
    with the count of every tab (``specivo.web.issue_tabs``).
    """
    from specivo.web.issue_tabs import issue_tab_counts

    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)
    anonymous = user.is_anonymous

    resolved = await _resolve_issue_project_for_reader(db, issue_ref, user)
    if resolved is None:
        return refuse_anonymous_web(request)
    project, issue = resolved
    if redirect := _retired_ref_redirect(request, issue_ref, issue):
        return redirect
    await load_project_navigation(request, db, user, project)
    await search_impressions.record_open(
        db,
        user,
        request.query_params.get("sid"),
        request.query_params.get("sr"),
        refs=(f"issue:{issue.id}",),
        kinds=("comment", "journal"),
    )
    # Opening the issue marks the reader's unread notifications about it
    # read; the store queues ``notification.changed`` for their other tabs.
    # The header's badge, counted before this, drops them too. With nothing
    # unread at all (the header counted 0) there is nothing to mark.
    if not anonymous and header_notifications_unread(request) != 0:
        header_notifications_read(request, await _notification_svc.mark_read_for_issue(db, user, issue.id))

    flags = await _issue_page_permissions(db, user, project)
    counts = await issue_tab_counts(
        db,
        user,
        project,
        issue,
        development=not anonymous,
        time_entries=flags["can_view_time_entries"],
        ai_usage=flags["show_ai_usage_tab"],
        agents=flags["show_agents_tab"],
        active_sprint=not anonymous,
    )

    # NOTE: these awaits are sequential on purpose. They are logically
    # independent and we explored wrapping them in asyncio.gather() on
    # fan-out sessions from the session factory — but the test harness
    # uses a single rollback-based connection for isolation (see
    # _make_test_get_db in conftest_base). New sessions from the global
    # factory bypass that connection and cannot see uncommitted fixture
    # state, so gather breaks integration tests. Left sequential; the wins
    # come from reading each thing once and from htmx-deferred tabs.
    window = await activity_window(db, user, issue, activity_page)
    journals = window["journals"]
    lookups = await _get_lookups(db)

    # Relations are visibility-filtered in the service, so one pointing at an
    # issue this reader cannot see is dropped along with its key. It is the one
    # list below that an anonymous visitor still gets.
    relations = await _relation_svc.list_for_issue(db, issue, user)

    sidebar = await _issue_sidebar(db, user, project, issue)
    members = sidebar["members"]
    controls = await _member_controls(db, user, issue, journals, sidebar["issue_schemas"])
    comment_files = await comment_files_context(db, user, issue.project_id, journals)

    # Resolve which KEY-123 references in the rendered text are issues the
    # reader may see (anonymous visitors by the anonymous rules), so the
    # markdown filter links only those; any other renders like an unknown key.
    # Likewise where [[KEY:Page]] links go: a wiki the reader may not read looks like a missing page.
    texts = [issue.description, *[j.notes for j in journals]]
    known_issue_refs = await _issue_svc.resolve_known_issue_refs(db, user, *texts)
    wiki_link_keys = await resolve_wiki_link_keys(db, user, *texts)

    # Bare filenames in the description and comments resolve against this
    # issue's own attachments that the reader may open (none for anonymous).
    # The reader was just shown the issue, so it is not checked again.
    attachment_map = await _attachment_svc.build_issue_attachment_map(db, issue.id, user, issue_visible=True)

    # Anonymous visitors get it too: on an issue they may see, the number is no secret.
    issue_imported_from = await imported_from(db, issue.id)
    # The forge issue this one mirrors; the reader may see the issue, so its link is no secret either.
    issue_mirror_link = await mirror_link_for_issue(db, issue)

    # Names for the ids the activity feed's field changes hold.
    issue_schemas_here = [s for s in sidebar["issue_schemas"] if s.content_type == "issue"]
    lookup_maps = await activity_lookup_maps(
        db,
        user,
        journals,
        members=members,
        sprint_id=issue.sprint_id,
        schemas_by_project=None if anonymous else {project.id: issue_schemas_here},
    )

    # The people and versions the issue's user and version fields hold, named as history names them.
    value_names = (
        {}
        if anonymous
        else await metadata_value_names(db, user, sidebar["issue_schemas"], issue.issue_metadata, members=members)
    )
    development = await _issue_development(db, user, project, issue)
    decisions = await decision_detail.item_context(db, user, project, (ISSUE, issue.id))
    schedule = await schedule_notice_context(db, user, issue, can_edit=flags["can_edit_issue"])

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/detail.html",
        context={
            "user": user,
            "anonymous": anonymous,
            "anon_can_view_issues": anonymous,
            "active_page": "issues",
            "active_project": project,
            "project": project,
            "issue": issue,
            "thread_tree": build_thread_tree(journals),
            "trail_journal_ids": await evidence_trail.journal_ids(db, user, project.id, journals),
            "members": members,
            "lookup_maps": lookup_maps,
            "imported_from": issue_imported_from,
            "mirror_link": issue_mirror_link,
            "time_entry_count": counts.time_entries,
            "time_logged": counts.time_logged,
            "agent_time_logged": counts.agent_time_logged,
            "relation_count": len(relations),
            **development,
            "dev_count": counts.development,
            "current_sprint": sidebar["current_sprint"],
            "relations": relations,
            **flags,
            **schedule,
            **decisions,
            "ai_usage_count": counts.ai_usage,
            "agent_session_count": counts.agent_blocks,
            "issue_tags": sidebar["issue_tags"],
            **controls,
            **comment_files,
            "metadata_value_names": value_names,
            # Computed metadata is derived from the project's configuration,
            # which is not part of what an anonymous visitor may read.
            "issue_metadata": {} if anonymous else merge_computed(issue.issue_metadata, project.settings),
            "known_issue_refs": known_issue_refs,
            "wiki_link_keys": wiki_link_keys,
            "attachment_map": attachment_map,
            "watchers": sidebar["watchers"],
            "is_watching": any(w.id == user.id for w in sidebar["watchers"]),
            "last_activity_at": _last_activity_at(issue, window["newest_journal_at"]),
            **window,
            "active_sprint_id": counts.active_sprint_id,
            # What was typed into the Move card when it named no project (see move_issue_form).
            "move_error": move_error and not anonymous,
            # The live indicator (pill, banner) for a signed-in reader; no query.
            "live": live_issue_config(user, project, issue),
            **lookups,
        },
    )


@short_router.get("/issue/{issue_ref}/edit/", response_class=HTMLResponse)
async def issue_edit_form(
    issue_ref: str,
    request: Request,
    user: WebUser,
    reader_issue: IssueForReader,
    db: AsyncSession = DB_SESSION,
    status_id: int | None = Query(None),
) -> Response:
    """Render the issue edit form.

    ``status_id`` preselects a status: the board sends a card here when the
    status it was dropped on needs fields the issue does not have yet.
    """
    project, issue = reader_issue
    if redirect := _retired_ref_redirect(request, issue_ref, issue, "edit/"):
        return redirect
    if not await check_permission(user, project.id, Permission.EDIT_ISSUES, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    lookups = await _get_lookups(db)
    members = await _project_svc.list_members(db, project)
    versions_result = await db.execute(select(Version).where(Version.project_id == project.id))
    # The target version select lists versions as every picker does.
    versions = picker_order(versions_result.scalars().all())

    # Load metadata schemas for this project
    from specivo.schemas.metadata_schema import MetadataSchemaOut
    from specivo.services.metadata_schema_service import MetadataSchemaService

    schema_svc = MetadataSchemaService()
    metadata_schemas = await schema_svc.list_for_project(db, project.id)
    metadata_schemas_data = [MetadataSchemaOut.model_validate(s).model_dump(mode="json") for s in metadata_schemas]
    can_manage_relations = await check_permission(user, project.id, Permission.MANAGE_ISSUE_RELATIONS, db)
    can_set_private = await check_permission(user, project.id, Permission.SET_ISSUES_PRIVATE, db)

    issue_tags = _tags_to_dicts(await _tag_svc.tags_for_issue(db, issue.id))

    parent_key = ""
    if issue.parent_id is not None:
        try:
            parent = await _issue_svc.get_by_id(db, issue.parent_id, user=user)
        except NotFoundError:
            pass
        else:
            parent_key = parent.display_key

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/form.html",
        context={
            "user": user,
            "active_page": "issues",
            "active_project": project,
            "project": project,
            "issue": issue,
            "mode": "edit",
            "parent_key": parent_key,
            "can_manage_relations": can_manage_relations,
            "can_set_private": can_set_private,
            "members": members,
            "versions": versions,
            "metadata_schemas_data": metadata_schemas_data,
            "issue_metadata": issue.issue_metadata or {},
            "issue_tags": issue_tags,
            "preselect_status_id": (
                status_id
                if status_id != issue.status_id and any(s.id == status_id for s in lookups["statuses"])
                else None
            ),
            **lookups,
        },
    )


async def _description_change(db: AsyncSession, issue: Issue, journal_id: int, user: User) -> JournalDetail | None:
    """The description change recorded in *journal_id*, if that journal belongs to *issue*.

    The journal id comes from the URL, so it must be checked against the issue
    whose access was verified; private journals need View private notes (or
    to be the reader's own), as in the activity feed.
    """
    from specivo.models.journal import Journal, JournalDetail

    stmt = (
        select(JournalDetail)
        .join(Journal, JournalDetail.journal_id == Journal.id)
        .where(
            JournalDetail.journal_id == journal_id,
            JournalDetail.prop_key == "description",
            Journal.issue_id == issue.id,
        )
    )
    stmt = stmt.where(await _journal_svc.readable_clause(db, user, issue.project_id))
    return (await db.execute(stmt)).scalars().first()


@short_router.get("/issue/{issue_ref}/versions/{journal_id}/", response_class=HTMLResponse)
async def issue_description_diff(
    issue_ref: str,
    journal_id: int,
    request: Request,
    user: WebUser,
    reader_issue: IssueForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render a description diff page for a specific journal entry."""
    import difflib

    project, issue = reader_issue

    detail = await _description_change(db, issue, journal_id, user)
    if detail is None:
        raise HTTPException(status_code=404, detail="Description change not found")

    old_text = detail.old_value or ""
    new_text = detail.new_value or ""

    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile="Previous",
            tofile="Current",
            lineterm="",
        )
    )

    # Load all description versions for the history table
    from specivo.models.journal import Journal, JournalDetail
    from specivo.models.user import User as UserModel

    all_desc_changes = (
        await db.execute(
            select(
                JournalDetail.journal_id,
                JournalDetail.old_value,
                JournalDetail.new_value,
                Journal.created_at,
                Journal.user_id,
                UserModel.login,
                UserModel.display_name,
                UserModel.avatar_url,
                UserModel.preferences,
            )
            .join(Journal, JournalDetail.journal_id == Journal.id)
            .join(UserModel, Journal.user_id == UserModel.id)
            .where(
                JournalDetail.prop_key == "description",
                Journal.issue_id == issue.id,
                await _journal_svc.readable_clause(db, user, issue.project_id),
            )
            .order_by(Journal.created_at.desc(), Journal.id.desc())
        )
    ).all()

    # Check if the earliest change has old_value — if so, there was an original
    # description at issue creation that was never stored as version 0.
    # Synthesize it so the diff view shows the proper baseline.
    has_synthetic_v0 = False
    if all_desc_changes:
        earliest = all_desc_changes[-1]  # ordered DESC, so last = earliest
        if earliest[1] is not None:  # old_value is not None → original existed
            # Check if there's already a version 0 (old_value=None entry)
            has_v0 = any(row[1] is None for row in all_desc_changes)
            if not has_v0:
                has_synthetic_v0 = True

    # Build version list: newest first, numbered from len down to 1
    total_versions = len(all_desc_changes) + (1 if has_synthetic_v0 else 0)
    versions = []
    for idx, row in enumerate(all_desc_changes):
        version_num = total_versions - idx
        prefs = row[8] or {}
        versions.append(
            {
                "num": version_num,
                "journal_id": row[0],
                "author_login": row[5],
                "author_name": row[6] or row[5],
                "author_avatar": row[7],
                "author_color": prefs.get("avatar_color", ""),
                "date": row[3],
                "is_current": idx == 0,
                "is_selected": row[0] == journal_id,
            }
        )

    # Append synthetic version 0 (original description) for issues created before the fix
    if has_synthetic_v0:
        # Use the issue author (who wrote the original description), not the first editor
        author_result = await db.execute(select(UserModel).where(UserModel.id == issue.author_id))
        issue_author = author_result.scalar_one()
        author_prefs = issue_author.preferences or {}
        versions.append(
            {
                "num": 1,
                "journal_id": None,
                "author_login": issue_author.login,
                "author_name": issue_author.display_name or issue_author.login,
                "author_avatar": issue_author.avatar_url,
                "author_color": author_prefs.get("avatar_color", ""),
                "date": issue.created_at,
                "is_current": False,
                "is_selected": False,
                "is_synthetic": True,
            }
        )

    # Find selected version number for display
    selected_version = next((v for v in versions if v["is_selected"]), None)
    selected_num: int | None = selected_version["num"] if selected_version else None
    prev_num = selected_num - 1 if selected_num is not None and selected_num > 1 else None

    known_issue_refs = await _issue_svc.resolve_known_issue_refs(db, user, old_text, new_text)
    wiki_link_keys = await resolve_wiki_link_keys(db, user, old_text, new_text)
    attachment_map = await _attachment_svc.build_issue_attachment_map(db, issue.id, user)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/description_diff.html",
        context={
            "user": user,
            "active_page": "issues",
            "active_project": project,
            "project": project,
            "issue": issue,
            "old_text": old_text,
            "new_text": new_text,
            "selected_num": selected_num,
            "prev_num": prev_num,
            "versions": versions,
            "diff_lines": diff_lines,
            "known_issue_refs": known_issue_refs,
            "wiki_link_keys": wiki_link_keys,
            "attachment_map": attachment_map,
        },
    )


@short_router.post("/issue/{issue_ref}/versions/{journal_id}/restore/", response_class=HTMLResponse)
async def restore_description_version(
    issue_ref: str,
    journal_id: int,
    request: Request,
    user: WebUser,
    reader_issue: IssueForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Restore a previous description version by PATCHing the issue."""

    project, issue = reader_issue

    if not await check_permission(user, issue.project_id, "edit_issues", db):
        raise HTTPException(status_code=403, detail="Permission denied")

    detail = await _description_change(db, issue, journal_id, user)
    if detail is None:
        raise HTTPException(status_code=404, detail="Description version not found")

    # Restore old_value as the new description
    from specivo.schemas.issue import IssueUpdate

    update_data = IssueUpdate(description=detail.old_value or "", lock_version=issue.lock_version)
    await _issue_svc.update(db, issue, update_data, user)

    return redirect_to(
        f"/issue/{issue_ref}/",
        status_code=302,
    )


@short_router.post("/issue/{issue_ref}/move/", response_class=HTMLResponse)
async def move_issue_form(
    issue_ref: str,
    request: Request,
    user: WebUser,
    reader_issue: IssueForReader,
    target_project_key: str = Form(...),
    notes: str | None = Form(None),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Move an issue to another project from the web UI, then redirect to it."""
    from specivo.core.exceptions import ValidationError

    _project, issue = reader_issue
    if not await check_permission(user, issue.project_id, "edit_issues", db):
        raise HTTPException(status_code=403, detail="Permission denied")

    # The field takes free text: a key (or a project's old key) picked from
    # the suggestions or typed. Anything that names no project the user can
    # reach goes back to the page with a message, the issue unchanged. The
    # typed text is not carried in the URL: a crafted link could otherwise
    # put arbitrary words into the page's error message.
    typed = target_project_key.strip()
    try:
        target = await _project_svc.get_by_key(db, typed.upper())
        await _project_svc.require_project_access(db, target, user)
    except NotFoundError:
        return redirect_to(f"/issue/{issue.display_key}/?move_error=1", status_code=303)
    if not await check_permission(user, target.id, "add_issues", db):
        raise HTTPException(status_code=403, detail="Permission denied in target project")

    try:
        moved = await _issue_svc.move(db, issue, target, user, notes=notes or None)
    except AppError as exc:
        if isinstance(exc, ValidationError):
            raise HTTPException(status_code=400, detail=exc.message) from exc
        if exc.code in WORKFLOW_CODES:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        raise

    return redirect_to(f"/issue/{moved.display_key}/", status_code=302)
