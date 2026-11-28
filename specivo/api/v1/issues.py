"""Issues API — CRUD, filtering, ?include= support."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, Query, Request, Response, UploadFile, status
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.datastructures import UploadFile as StarletteUploadFile

from specivo.api.v1.tags import _log_tag as log_tag_event
from specivo.core.app_url import prefixed
from specivo.core.constants import (
    DEVELOPMENT_TIMELINE_DEFAULT_LIMIT,
    DEVELOPMENT_TIMELINE_MAX_LIMIT,
    DEVELOPMENT_TIMELINE_MAX_OFFSET,
)
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import (
    AnonymousAccessDeniedError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from specivo.core.i18n import gettext as _
from specivo.core.rate_limit import enforce_rate_limit, rate_limit
from specivo.core.security import get_current_user, get_reader
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.user import User
from specivo.schemas.agent_session import (
    AgentSessionCostOut,
    IssueAgentSessionOut,
    WorkActivityCategoryOut,
    WorkActivityCommandOut,
    WorkActivityCommitOut,
    WorkActivityDayOut,
    WorkActivityFileOut,
    WorkActivityMcpServerOut,
    WorkActivityOut,
    WorkActivitySegmentOut,
    WorkActivityThreadOut,
    WorkActivityTotalsOut,
)
from specivo.schemas.ai_usage import IssueAgentTimeOut
from specivo.schemas.attachment import AttachmentOut
from specivo.schemas.bulk import BulkDeleteRequest, BulkResult, BulkUpdateRequest
from specivo.schemas.common import IdName, PaginatedResponse
from specivo.schemas.issue import (
    IssueCreate,
    IssueListResponse,
    IssueMove,
    IssueOut,
    IssueUpdate,
    IssueUpdateOut,
    IssueWithChildren,
    MetadataFieldOut,
    SimilarIssueOut,
    issue_out,
)
from specivo.schemas.journal import (
    AddCommentRequest,
    JournalAttachmentOut,
    JournalDetailOut,
    JournalOut,
    ResolveThreadRequest,
)
from specivo.schemas.money import MoneyOut
from specivo.schemas.repository import DevelopmentKind, IssueDevelopmentOut, MoveDevelopmentItemIn
from specivo.schemas.saved_filter import SavedFilterDefinition
from specivo.schemas.watcher import WatcherOut
from specivo.schemas.workflow import AllowedStatusesOut
from specivo.services.activity_lookups import ActivityLookups, activity_lookup_maps, metadata_value_names
from specivo.services.agent_time_service import AgentTimeService
from specivo.services.agent_timeline_service import BLOCKS_PER_PAGE, AgentBlock, AgentPage, AgentTimelineService
from specivo.services.agent_work_summary import ActivityTotals, BlockActivity
from specivo.services.attachment_service import AttachmentService
from specivo.services.bulk_service import BulkService
from specivo.services.comment_service import CommentService
from specivo.services.computed_metadata_service import computed_values, load_project_settings
from specivo.services.issue_list_filters import parse_assignee, parse_id, parse_version, time_bound
from specivo.services.issue_service import IssueService
from specivo.services.issue_source_ref_service import imported_from
from specivo.services.journal_service import JournalService
from specivo.services.metadata_fields import field_labels, humanise, issue_schemas
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.reaction_service import ReactionService
from specivo.services.repository_service import development_for_issue
from specivo.services.saved_filter_service import SavedFilterService
from specivo.services.security_audit_service import AuditEvent
from specivo.services.similar_issue_service import SimilarIssueService
from specivo.services.tag_service import TagService
from specivo.services.watcher_service import WatcherService
from specivo.services.workflow_service import WorkflowService

router = APIRouter(tags=["issues"])
_service = IssueService()
_bulk_service = BulkService()
_project_service = ProjectService()
_tag_service = TagService()
_journal_service = JournalService()
_watcher_service = WatcherService()
_attachment_service = AttachmentService()
_comment_service = CommentService()
_saved_filter_service = SavedFilterService()
_workflow_service = WorkflowService()
_reaction_svc = ReactionService()
_similar_service = SimilarIssueService()
_agent_timeline = AgentTimelineService()
_agent_time = AgentTimeService()

# Per user: the new issue form asks at most once a second while someone types.
_SIMILAR_ISSUES_RATE_LIMIT = ("similar_issues", 60, 60)


# ---------------------------------------------------------------------------
# Response helper
# ---------------------------------------------------------------------------


def _issue_out(issue: Issue, computed: dict | None = None) -> IssueOut:
    """Build an IssueOut; see :func:`specivo.schemas.issue.issue_out`."""
    return issue_out(issue, computed)


# ---------------------------------------------------------------------------
# Issue autocomplete (cross-project, lightweight)
# ---------------------------------------------------------------------------


@router.get("/issues/autocomplete/")
async def issue_autocomplete(
    q: str = Query(..., min_length=2, max_length=100),
    limit: int = Query(8, ge=1, le=25),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[dict]:
    """Lightweight issue autocomplete — searches by key and subject via SQL ILIKE.

    Returns only issues the user may see, with the same visibility rules as
    issue listing. No FTS, no vectors — a fast query for autocomplete dropdowns.
    """
    return await _service.autocomplete(db, q, current_user, limit=limit)


# ---------------------------------------------------------------------------
# Project-scoped endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{project_key}/issues/",
    response_model=IssueOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_issue(
    project_key: str,
    data: IssueCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueOut:
    """Create a new issue in the given project."""
    project = await _project_service.get_by_key(db, project_key.upper())
    await _project_service.require_project_access(db, project, current_user)
    if not await check_permission(current_user, project.id, "add_issues", db, request=request):
        raise PermissionDeniedError("You do not have permission to create issues in this project")
    # Override project_key in body to match path param
    data = data.model_copy(update={"project_key": project.key})
    if data.parent_id is not None:
        # A parent the caller cannot see is "not found", like a missing one.
        await _service.load_parent(db, data.parent_id, project.id, current_user)
    issue = await _service.create(db, project, data, current_user)
    if data.tags:
        diff = await _tag_service.set_issue_tags(db, project, issue.id, data.tags, current_user)
        for name in diff["added"]:
            await log_tag_event(
                db,
                request,
                AuditEvent.TAG_ADDED,
                current_user,
                project,
                None,
                {"name": name, "issue_ref": issue.display_key},
            )
    # The session dependency already commits before the response is sent;
    # committing here as well is harmless and keeps the reload below on
    # committed data.
    await db.commit()
    # Reload with relationships for response
    issue = await _service.get_with_relations(db, issue.id)
    return _issue_out(issue, computed_values(project.settings))


#: Issue list parameters a saved filter fills in when the request leaves them out.
_SAVED_FILTER_PLAIN_FIELDS = (
    "tracker_id",
    "priority_id",
    "category_id",
    "author_id",
    "subject_contains",
    "created_after",
    "created_before",
    "updated_after",
    "updated_before",
)
#: Parameters with a default value: a saved filter overrides the default, not an explicit value.
_SAVED_FILTER_DEFAULTED_FIELDS = {"status": "open", "sort": "created_at:desc"}


def _with_saved_filter_defaults(params: dict[str, Any], fd: dict[str, Any]) -> dict[str, Any]:
    """*params* with the saved filter definition *fd* filling in what the request left out."""
    merged = dict(params)
    for name, default in _SAVED_FILTER_DEFAULTED_FIELDS.items():
        if merged[name] == default and name in fd:
            merged[name] = fd[name]
    for name in _SAVED_FILTER_PLAIN_FIELDS:
        if merged[name] is None and name in fd:
            merged[name] = fd[name]
    if merged["assigned_to_id"] is None and "assigned_to_id" in fd:
        merged["assigned_to_id"] = str(fd["assigned_to_id"])
    if merged["version_id"] is None and merged["fixed_version_id"] is None:
        for name in ("fixed_version_id", "version_id"):
            if fd.get(name) is not None:
                merged["fixed_version_id"] = str(fd[name])
                break
    if merged["tag_id"] is None and "tag_id" in fd:
        merged["tag_id"] = parse_id(fd["tag_id"])
    return merged


def _issue_list_filters(params: dict[str, Any], user: User) -> dict[str, Any]:
    """The ``IssueService.list_issues`` filters for the list parameters *params*."""
    # "me" stands for the caller (which matches nothing for an anonymous
    # visitor); "none" selects unassigned issues. Anything unparseable is ignored.
    resolved_assigned_to = parse_assignee(params["assigned_to_id"], me_id=user.id)

    raw_version = params["fixed_version_id"] if params["fixed_version_id"] is not None else params["version_id"]
    resolved_version = parse_version(raw_version)
    if raw_version is not None and raw_version.strip() and resolved_version is None:
        raise ValidationError("version_id must be a version id or 'none'", field="fixed_version_id")

    return {
        "status": params["status"],
        "tracker_id": params["tracker_id"],
        "assigned_to_id": resolved_assigned_to,
        "priority_id": params["priority_id"],
        "category_id": params["category_id"],
        "version_id": resolved_version,
        "tag_id": params["tag_id"],
        "author_id": params["author_id"],
        "subject_contains": params["subject_contains"],
        "created_after": time_bound(params["created_after"]),
        "created_before": time_bound(params["created_before"], end_of_day=True),
        "updated_after": time_bound(params["updated_after"]),
        "updated_before": time_bound(params["updated_before"], end_of_day=True),
    }


@router.get(
    "/projects/{project_key}/issues/",
    response_model=IssueListResponse,
)
async def list_issues(  # noqa: PLR0913
    project_key: str,
    status_filter: str | None = Query(
        default="open",
        alias="status",
        description=(
            "'open' (any non-closed status), 'closed' (any closed status), 'all', "
            "a numeric status id, or a status name (case-insensitive). "
            "An unknown value returns 422 rather than being ignored."
        ),
    ),
    tracker_id: int | None = Query(default=None),
    assigned_to_id: str | None = Query(
        default=None, description="A user id, 'me' (the caller) or 'none' (unassigned issues)."
    ),
    priority_id: int | None = Query(default=None),
    category_id: int | None = Query(default=None),
    version_id: str | None = Query(
        default=None, description="Target version id, or 'none' for issues without one. Same as fixed_version_id."
    ),
    fixed_version_id: str | None = Query(
        default=None, description="Target version id, or 'none' for issues without one."
    ),
    tag_id: int | None = Query(default=None),
    author_id: int | None = Query(default=None),
    subject_contains: str | None = Query(default=None),
    created_after: date | datetime | None = Query(default=None, description="A date (that whole day) or timestamp."),
    created_before: date | datetime | None = Query(default=None, description="A date (that whole day) or timestamp."),
    updated_after: date | datetime | None = Query(default=None, description="A date (that whole day) or timestamp."),
    updated_before: date | datetime | None = Query(default=None, description="A date (that whole day) or timestamp."),
    sort: str = Query(default="created_at:desc"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=25, ge=1, le=200),
    saved_filter_id: int | None = Query(default=None),
    current_user: User = Depends(get_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> IssueListResponse:
    """List issues for a project with optional filtering, sorting, and pagination."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)

    if current_user.is_anonymous:
        # Reaching the project is not enough. A project opted in to the wiki
        # alone must refuse issue reads outright: answering with an empty list
        # would confirm both that the project exists and that it is open to
        # anonymous visitors.
        if not await check_permission(current_user, project.id, Permission.VIEW_ISSUES, db):
            raise AnonymousAccessDeniedError()
        # A saved filter belongs to the person who created it. Resolving one
        # here would hand a stranger somebody else's filter definition.
        if saved_filter_id is not None:
            raise AnonymousAccessDeniedError()

    params: dict[str, Any] = {
        "status": status_filter,
        "tracker_id": tracker_id,
        "assigned_to_id": assigned_to_id,
        "priority_id": priority_id,
        "category_id": category_id,
        "version_id": version_id,
        "fixed_version_id": fixed_version_id,
        "tag_id": tag_id,
        "author_id": author_id,
        "subject_contains": subject_contains,
        "created_after": created_after,
        "created_before": created_before,
        "updated_after": updated_after,
        "updated_before": updated_before,
        "sort": sort,
    }
    # If a saved filter is specified, load it and use its definition as defaults
    if saved_filter_id is not None:
        sf = await _saved_filter_service.get_visible(db, saved_filter_id, project.id, current_user)
        try:
            # Typed like the query parameters: a stored definition of the wrong
            # shape (saved before definitions were checked) is a 422, not a 500.
            fd = SavedFilterDefinition.model_validate(sf.filter_definition).model_dump(exclude_unset=True)
        except PydanticValidationError as exc:
            raise ValidationError(f"Saved filter {sf.id} has an invalid definition: {exc.errors()[0]['msg']}") from None
        params = _with_saved_filter_defaults(params, fd)
    filters = _issue_list_filters(params, current_user)
    sort = params["sort"]

    issues, total_count = await _service.list_issues(
        session=db,
        project_id=project.id,
        filters=filters,
        sort=sort,
        offset=offset,
        limit=limit,
        user=current_user,
    )

    # Computed metadata is derived from the project's configuration, which is
    # not part of what an anonymous visitor may read.
    project_computed = None if current_user.is_anonymous else computed_values(project.settings)
    return IssueListResponse(
        total_count=total_count,
        offset=offset,
        limit=limit,
        items=[_issue_out(i, project_computed) for i in issues],
    )


@router.get("/projects/{project_key}/issues/similar/", response_model=list[SimilarIssueOut])
async def similar_issues(
    project_key: str,
    request: Request,
    response: Response,
    q: str = Query(..., min_length=1, max_length=255, description="The title being typed."),
    limit: int = Query(5, ge=1, le=10),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[SimilarIssueOut]:
    """Issues of the project whose subject resembles *q*, most similar first.

    For the new issue form, to spot a duplicate before filing it, so it needs
    ``add_issues``. Only issues the caller may see are returned. An empty list
    when the feature is off for the instance or the project, when nothing is
    similar enough, or when the search ran out of time.
    """
    # Bucketed per user: the plain ``rate_limit()`` dependency runs before
    # authentication and would count every user behind one address together.
    request.state.rate_limit_user_id = current_user.id
    await enforce_rate_limit(request, response, *_SIMILAR_ISSUES_RATE_LIMIT)

    project = await _project_service.get_by_key(db, project_key.upper())
    await _project_service.require_project_access(db, project, current_user)
    if not await check_permission(current_user, project.id, Permission.ADD_ISSUES, db, request=request):
        raise PermissionDeniedError("You do not have permission to create issues in this project")
    if not await _similar_service.is_enabled(db, project):
        return []

    found = await _similar_service.find(db, project, current_user, q, limit)
    return [
        SimilarIssueOut(
            key=item.key,
            subject=item.subject,
            status=IdName(id=item.status_id, name=item.status_name),
            is_closed=item.is_closed,
            score=round(item.score, 3),
        )
        for item in found
    ]


# ---------------------------------------------------------------------------
# Bulk operations (must be before {issue_ref} routes to avoid path conflicts)
# ---------------------------------------------------------------------------


@router.post("/issues/bulk-update/", response_model=BulkResult)
async def bulk_update_issues(
    data: BulkUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> BulkResult:
    """Bulk update multiple issues. Returns per-issue success/failure."""
    return await _bulk_service.bulk_update(db, data.issue_ids, data.updates, current_user)


@router.post("/issues/bulk-delete/", response_model=BulkResult)
async def bulk_delete_issues(
    data: BulkDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> BulkResult:
    """Bulk delete multiple issues. Returns per-issue success/failure."""
    return await _bulk_service.bulk_delete(db, data.issue_ids, current_user)


# ---------------------------------------------------------------------------
# Global issue endpoints (by display key or numeric ID)
# ---------------------------------------------------------------------------


# What ``?include=`` may ask for on behalf of a visitor without an account.
# Watchers name people and attachments are out of scope for anonymous reading
# altogether, so both are dropped from the request rather than served empty.
_ANONYMOUS_INCLUDES = frozenset({"children", "journals"})


@router.get("/issues/{issue_ref}/", response_model=IssueWithChildren)
async def get_issue(
    issue_ref: str,
    request: Request,
    include: str | None = Query(default=None),
    current_user: User = Depends(get_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> IssueWithChildren:
    """Get an issue by display key (e.g. ACME-42) or internal numeric ID.

    Supports ``?include=`` with a comma-separated list of:
    - ``children`` — direct child issues (nested set)
    - ``journals`` — activity stream entries (field changes + comments)
    - ``watchers`` — users subscribed to the issue
    - ``attachments`` — file attachments

    Unknown include values are silently ignored.

    An anonymous visitor may ask only for ``children`` and ``journals``;
    ``watchers`` and ``attachments`` are dropped exactly as an unknown value
    would be. Both surviving includes are visibility-filtered in their own
    right — children through ``list_visible_children``, journals by excluding
    the private ones — so neither shows more than the issue itself does.
    """
    anonymous = current_user.is_anonymous
    try:
        issue = await _service.get_by_display_key_with_relations(db, issue_ref, user=current_user)
    except NotFoundError:
        # An anonymous visitor is never told that an issue exists but is out
        # of reach. A reference naming nothing, one naming an issue in a
        # project they cannot read, and one naming a private issue in a
        # project they can all produce the same 401.
        if anonymous:
            raise AnonymousAccessDeniedError() from None
        raise

    computed = None if anonymous else computed_values(await load_project_settings(db, issue.project_id))
    out = _issue_out(issue, computed)

    # Audit log the resource view. Skipped entirely for anonymous visitors:
    # the log exists to attribute a read to somebody, and a crawler walking
    # every issue would write one row per request under a single principal,
    # burying the entries that identify a real person.
    if not anonymous:
        try:
            from specivo.services.security_audit_service import SecurityAuditService

            _audit_service = SecurityAuditService()
            await _audit_service.log_resource_viewed(
                session=db,
                user_id=current_user.id,
                resource="issue",
                resource_key=issue.display_key,
                resource_id=issue.id,
                project_id=issue.project_id,
                request=request,
            )
        except Exception:
            import logging

            logging.getLogger(__name__).warning("Failed to log resource view audit", exc_info=True)

    children: list[IssueOut] = []
    journals_out: list[JournalOut] | None = None
    watchers_out: list[WatcherOut] | None = None
    attachments_out: list[AttachmentOut] | None = None

    # Parse ?include= comma-separated list
    include_set: set[str] = set()
    if include:
        include_set = {v.strip() for v in include.split(",")}
    if anonymous:
        include_set &= _ANONYMOUS_INCLUDES

    if "children" in include_set:
        # Direct children only (not all descendants), filtered by visibility.
        child_issues = await _service.list_visible_children(db, issue, current_user)
        children = [_issue_out(c, computed) for c in child_issues]

    if "journals" in include_set:
        raw_journals = await _journal_service.list_for_issue(
            db,
            issue.id,
            include_private=await _journal_service.can_view_private_notes(db, current_user, issue.project_id),
            own_private_of=current_user.id,
        )
        # Collect resolved_by user IDs and load them in batch
        resolved_by_ids = {j.resolved_by_id for j in raw_journals if j.resolved_by_id is not None}
        resolved_by_map: dict[int, User] = {}
        if resolved_by_ids:
            user_result = await db.execute(select(User).where(User.id.in_(resolved_by_ids)))
            for u in user_result.scalars().all():
                resolved_by_map[u.id] = u
        names = await _journal_names(db, current_user, raw_journals)
        files = await _attachment_service.comment_attachments(db, raw_journals, current_user)
        journals_out = [
            _journal_out(
                j,
                names,
                anonymous=anonymous,
                resolved_by_user=resolved_by_map.get(j.resolved_by_id) if j.resolved_by_id else None,
                attachments=files.get(j.id),
            )
            for j in raw_journals
        ]

    if "watchers" in include_set:
        watcher_users = await _watcher_service.list_watchers(db, issue, viewer=current_user)
        watchers_out = [
            WatcherOut(
                id=u.id,
                login=u.login,
                display_name=u.display_name,
            )
            for u in watcher_users
        ]

    if "attachments" in include_set:
        raw_attachments = await _attachment_service.list_for_container(db, "Issue", issue.id)
        attachments_out = [
            AttachmentOut(
                id=a.id,
                container_type=a.container_type,
                container_id=a.container_id,
                filename=a.filename,
                disk_filename=a.disk_filename,
                content_type=a.content_type,
                filesize=a.filesize,
                description=a.description,
                content_hash=a.content_hash,
                author=IdName(id=a.author_id, name=a.author.display_name),
                created_at=a.created_at,
                updated_at=a.updated_at,
            )
            for a in raw_attachments
        ]

    return IssueWithChildren(
        **out.model_dump(),
        metadata_fields=await _metadata_fields(db, current_user, issue, out.metadata),
        imported_from=await imported_from(db, issue.id),
        children=children,
        journals=journals_out,
        watchers=watchers_out,
        attachments=attachments_out,
    )


async def _metadata_fields(db: AsyncSession, user: User, issue: Issue, metadata: dict) -> list[MetadataFieldOut]:
    """The issue's metadata fields with their names, and the people and versions they hold named for *user*.

    Named as the issue page names them (see :func:`metadata_value_names`),
    with display names, the API's convention for people.
    """
    if not metadata:
        return []
    schemas = await issue_schemas(db, {issue.project_id})
    applicable = [s for s in schemas if s.tracker_id is None or s.tracker_id == issue.tracker_id]
    labels = field_labels(schemas)
    names = await metadata_value_names(db, user, applicable, metadata, people_by_login=False)
    return [
        MetadataFieldOut(key=key, name=labels.get(key) or humanise(key), value=value, value_names=names.get(key, {}))
        for key, value in metadata.items()
    ]


@router.patch("/issues/{issue_ref}/", response_model=IssueUpdateOut)
async def update_issue(
    issue_ref: str,
    data: IssueUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueUpdateOut:
    """Partial update of an issue.

    ``lock_version`` in the request body must match the current DB value
    or the request is rejected with 409 Conflict.

    The response is the updated issue plus ``journal_id``: the history entry
    the edit created, or null when it changed nothing. Pass it as
    ``journal_id`` to ``POST /attachments/`` to record files with the edit.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, "edit_issues", db):
        raise PermissionDeniedError("You do not have permission to edit issues in this project")
    # Check set_issues_private permission if is_private is being changed
    if data.is_private is not None and data.is_private != issue.is_private:  # noqa: SIM102
        if not await check_permission(current_user, issue.project_id, "set_issues_private", db):
            raise PermissionDeniedError("You do not have permission to change issue privacy")
    # The service emits the domain event that notifies the people concerned.
    issue, journal = await _service.update_with_journal(db, issue, data, current_user)

    # Reload with relationships
    issue = await _service.get_with_relations(db, issue.id)
    await db.commit()  # commit before response to avoid reload race condition
    out = _issue_out(issue, computed_values(await load_project_settings(db, issue.project_id)))
    return IssueUpdateOut(**out.model_dump(), journal_id=journal.id if journal is not None else None)


@router.post("/issues/{issue_ref}/move/", response_model=IssueOut)
async def move_issue(
    issue_ref: str,
    data: IssueMove,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueOut:
    """Move an issue to another project.

    Requires edit permission in the source project and add permission in the
    target. Preserves history, comments, relations, attachments and stored
    metadata; clears project-scoped fields (version, sprint, category, tags).
    The issue keeps its internal id and gets a new per-project number; the old
    ``KEY-N`` still resolves.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, "edit_issues", db):
        raise PermissionDeniedError("You do not have permission to move this issue")
    target = await _project_service.get_by_key(db, data.target_project_key.upper())
    await _project_service.require_project_access(db, target, current_user)
    if not await check_permission(current_user, target.id, "add_issues", db):
        raise PermissionDeniedError("You do not have permission to create issues in the target project")
    issue = await _service.move(db, issue, target, current_user, notes=data.notes)
    await db.commit()
    issue = await _service.get_with_relations(db, issue.id)
    return _issue_out(issue, computed_values(target.settings))


@router.delete("/issues/{issue_ref}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_issue(
    issue_ref: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Delete an issue permanently."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, "delete_issues", db):
        raise PermissionDeniedError("You do not have permission to delete issues in this project")
    await _service.delete(db, issue, actor=current_user)


# ---------------------------------------------------------------------------
# Allowed statuses (workflow)
# ---------------------------------------------------------------------------


@router.get("/issues/{issue_ref}/development/", response_model=IssueDevelopmentOut, tags=["repositories"])
async def get_issue_development(
    issue_ref: str,
    kinds: list[DevelopmentKind] | None = Query(
        default=None,
        description="Timeline kinds to include (repeat the parameter); all when omitted.",
    ),
    offset: int = Query(default=0, ge=0, le=DEVELOPMENT_TIMELINE_MAX_OFFSET),
    limit: int = Query(default=DEVELOPMENT_TIMELINE_DEFAULT_LIMIT, ge=1, le=DEVELOPMENT_TIMELINE_MAX_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueDevelopmentOut:
    """The issue's development activity.

    Linked commits (newest first), pull/merge requests and branches as before;
    reviews, CI runs, deployments (with their environment type) and releases;
    a ``summary`` with counts and combined statuses; and ``timeline``: all of
    it in one list, newest first, filtered by ``kinds`` (``commit``,
    ``pull_request``, ``review``, ``ci``, ``deployment``, ``release``) and
    paged by ``offset`` and ``limit`` like other lists (``total_count``).

    Needs ``view_issues`` and an issue the caller may see; anything else is
    404. Commit author emails are never returned.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, Permission.VIEW_ISSUES, db):
        raise NotFoundError(f"Issue {issue_ref} not found")
    return await development_for_issue(db, issue.id, kinds=kinds, offset=offset, limit=limit)


def _agent_session_out(page: AgentPage, block: AgentBlock) -> IssueAgentSessionOut:
    """One block of an issue's agent sessions as the REST list returns it."""
    root = block.root
    primary = root.primary
    counters = page.counters[root.key]
    account = page.users.get(primary.user_id)
    cost = (page.costs or {}).get(root.key)
    cost_out = None
    if cost is not None:
        spend = cost.marginal.total if cost.marginal is not None else None
        api = cost.api_equivalent.total if cost.api_equivalent is not None else None
        cost_out = AgentSessionCostOut(
            entries=cost.entries,
            tokens=cost.tokens,
            currency=cost.currency,
            spend=MoneyOut.from_money(spend) if spend is not None else None,
            api_equivalent=MoneyOut.from_money(api) if api is not None else None,
            profiles=cost.profiles,
            unattended=cost.unattended,
        )
    return IssueAgentSessionOut(
        id=primary.id,
        session_ids=sorted(root.ids),
        user_id=primary.user_id,
        user_login=account.login if account else "",
        service_account=bool(account and account.is_service_account),
        client_name=primary.client_name,
        client_version=primary.client_version,
        client_types=sorted({row.client_type for row in root.rows if row.client_type}),
        external_session_id=primary.external_session_id,
        started_at=root.started_at,
        last_activity_at=root.last_activity_at,
        ended_at=root.ended_at,
        state=_agent_timeline.state_of(root, counters),
        tool_calls=counters.tool_calls,
        approvals_requested=counters.approvals_requested,
        approvals_resolved=counters.approvals_resolved,
        children=[child.primary.id for child in block.child_nodes()],
        cost=cost_out,
        work_activity=_work_activity_out(page.activities.get(root.key)),
    )


def _work_totals_out(totals: ActivityTotals) -> WorkActivityTotalsOut:
    return WorkActivityTotalsOut(
        rows=totals.rows,
        runs=totals.runs,
        seconds=totals.seconds,
        categories=[
            WorkActivityCategoryOut(category=c.category, count=c.count, seconds=c.seconds) for c in totals.categories
        ],
        files_changed=totals.files_changed,
        files_distinct=totals.files_distinct,
        lines_added=totals.lines_added,
        lines_removed=totals.lines_removed,
        test_runs=totals.test_runs,
        test_runs_failed=totals.test_runs_failed,
        subagents_spawned=totals.subagents_spawned,
        commands=[WorkActivityCommandOut(name=c.name, count=c.count, failed=c.failed) for c in totals.commands],
        mcp_servers=[
            WorkActivityMcpServerOut(server=m.server, count=m.count, seconds=m.seconds) for m in totals.mcp_servers
        ],
        files=[WorkActivityFileOut(path=f.path, edits=f.edits, added=f.added, removed=f.removed) for f in totals.files],
        files_outside=totals.files_outside,
        commits=[
            WorkActivityCommitOut(sha=c.sha, branch=c.branch, subject=c.subject, committed_at=c.committed_at)
            for c in totals.commits
        ],
        agent_types=totals.agent_types,
    )


def _work_activity_out(activity: BlockActivity | None) -> WorkActivityOut | None:
    """A block's work activity as the REST list returns it: the numbers the Agents tab shows."""
    if activity is None:
        return None
    return WorkActivityOut(
        totals=_work_totals_out(activity.totals),
        threads=[
            WorkActivityThreadOut(
                thread=t.thread,
                thread_kind=t.thread_kind,
                agent_type=t.agent_type,
                totals=_work_totals_out(t.totals),
                days=[WorkActivityDayOut(usage_date=d.usage_date, totals=_work_totals_out(d.totals)) for d in t.days],
            )
            for t in activity.threads
        ],
        timeline=[WorkActivitySegmentOut(start=s.start, end=s.end, category=s.category) for s in activity.timeline],
        truncated=activity.truncated,
        segments_omitted=activity.segments_omitted,
    )


@router.get(
    "/issues/{issue_ref}/agent-time/",
    response_model=IssueAgentTimeOut,
    tags=["ai-usage"],
)
async def get_issue_agent_time(
    issue_ref: str,
    include_subissues: bool = Query(True, description="Count the sub-issues the caller may see too."),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueAgentTimeOut:
    """Measured agent time of the issue: wall clock (union of the spans) and agent time (their sum).

    Counted from the issue's AI usage entries the caller may read, with the
    AI usage rules (``view_ai_usage`` and the role's AI usage visibility; the
    caller's own entries always), never from entries of issues the caller
    cannot see. Without ``view_ai_usage`` and without own entries the answer
    is zeros. ``estimate_hours`` are the agent-logged time entries the caller
    may read; they count as agent time only on issues without measured time.
    An issue the caller cannot see is 404.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if issue.project_id is None:
        raise NotFoundError(f"Issue {issue_ref} not found")
    project = await _project_service.get_by_key(db, issue.project_key)
    await _project_service.require_project_access(db, project, current_user)
    agent = await _agent_time.for_issue(db, current_user, project, issue, include_subissues=include_subissues)
    return IssueAgentTimeOut(
        issue=issue.display_key,
        include_subissues=include_subissues,
        wall_seconds=agent.wall_seconds,
        active_seconds=agent.active_seconds,
        measured_entries=agent.measured_entries,
        unmeasured_entries=agent.unmeasured_entries,
        versions=list(agent.versions),
        sessions=agent.sessions,
        partial_view=agent.partial_view,
        estimate_hours=float(agent.estimate_hours),
        estimate_counted_hours=float(agent.estimate_counted_hours),
        estimate_counted=agent.estimate_counted,
    )


@router.get(
    "/issues/{issue_ref}/agent-sessions/",
    response_model=PaginatedResponse[IssueAgentSessionOut],
    tags=["agent-sessions"],
)
async def list_issue_agent_sessions(
    issue_ref: str,
    request: Request,
    sub: bool = Query(False, description="Include the sessions of the sub-issues the caller may see."),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=BLOCKS_PER_PAGE, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[IssueAgentSessionOut]:
    """The agent sessions that worked on the issue, one per lineage root, most recently active first.

    A session belongs to the issue when it is on the issue (or, with ``sub``,
    on a visible sub-issue) or its client session id is on a usage entry of
    the issue; its parents and subagents join it, flattened to one level
    (``children``). Rows of one account with the same client session id (the
    MCP and webhook halves of one run) are one session. ``cost`` sums the
    session's AI usage in the project that the caller may read.
    ``work_activity`` is what the ai-usage reporter said the agent did on its
    own machine (tool runs by kind, files, tests, a labelled timeline, one
    entry per thread and, at the levels that carry them, commands, MCP
    servers, file paths and commits), from activity anchored to usage entries
    the caller may read under the AI usage rules; absent when there is none.

    An issue the caller cannot see is 404; without ``manage_project`` in its
    project (or an administrator) the answer is 403, as for the project's
    agent session endpoints. ``cost`` needs ``view_ai_usage`` too.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if issue.project_id is None:
        raise NotFoundError(f"Issue {issue_ref} not found")
    project = await _project_service.get_by_key(db, issue.project_key)
    await _project_service.require_project_access(db, project, current_user)
    if not await check_permission(current_user, project.id, Permission.MANAGE_PROJECT, db, request=request):
        raise PermissionDeniedError("You do not have permission to inspect agent sessions in this project")
    with_cost = await check_permission(current_user, project.id, Permission.VIEW_AI_USAGE, db)
    page = await _agent_timeline.page(
        db, current_user, project, issue, include_subtree=sub, offset=offset, limit=limit, with_cost=with_cost
    )
    return PaginatedResponse(
        total_count=page.total,
        offset=page.offset,
        limit=limit,
        items=[_agent_session_out(page, block) for block in page.blocks],
    )


async def _editable_issue(db: AsyncSession, issue_ref: str, user: User) -> Issue:
    """The issue, if *user* may see it (else 404) and edit it (else 403)."""
    issue = await _service.get_by_display_key(db, issue_ref, user=user)
    if not await check_permission(user, issue.project_id, Permission.VIEW_ISSUES, db):
        raise NotFoundError(f"Issue {issue_ref} not found")
    if not await check_permission(user, issue.project_id, Permission.EDIT_ISSUES, db):
        raise PermissionDeniedError("You do not have permission to edit this issue")
    return issue


async def _detach(
    db: AsyncSession,
    request: Request,
    issue_ref: str,
    item_type: str,
    item_id: int,
    user: User,
    target_ref: str | None = None,
) -> None:
    from specivo.services.repository_activity import detach_item

    issue = await _editable_issue(db, issue_ref, user)
    target = await _editable_issue(db, target_ref, user) if target_ref else None
    await detach_item(db, issue, item_type, item_id, actor=user, target=target, request=request)


@router.delete(
    "/issues/{issue_ref}/development/commits/{commit_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["repositories"],
)
async def detach_issue_commit(
    issue_ref: str,
    commit_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Detach a linked commit (``id`` in the development output) from the issue.

    Needs ``edit_issues`` on the issue. The detachment is kept: a later
    delivery of the same push never links the commit to this issue again.
    Its SHA leaves the issue's ``commits`` metadata. Audited
    (``development_link_detached``).
    """
    await _detach(db, request, issue_ref, "commit", commit_id, current_user)


@router.delete(
    "/issues/{issue_ref}/development/pull-requests/{pull_request_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["repositories"],
)
async def detach_issue_pull_request(
    issue_ref: str,
    pull_request_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Detach a linked pull/merge request (``id`` in the development output) from the issue.

    Needs ``edit_issues`` on the issue; kept like a detached commit. Audited
    (``development_link_detached``).
    """
    await _detach(db, request, issue_ref, "pull_request", pull_request_id, current_user)


@router.post(
    "/issues/{issue_ref}/development/commits/{commit_id}/move/",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["repositories"],
)
async def move_issue_commit(
    issue_ref: str,
    commit_id: int,
    data: MoveDevelopmentItemIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Move a linked commit to another issue.

    Needs ``edit_issues`` on both issues; the target must be in a project the
    repository may link to (its scope), else 422. The commit is detached from
    this issue for good and linked to the target. Audited
    (``development_link_moved``).
    """
    await _detach(db, request, issue_ref, "commit", commit_id, current_user, data.target_issue_ref)


@router.post(
    "/issues/{issue_ref}/development/pull-requests/{pull_request_id}/move/",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["repositories"],
)
async def move_issue_pull_request(
    issue_ref: str,
    pull_request_id: int,
    data: MoveDevelopmentItemIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Move a linked pull/merge request to another issue; like moving a commit.

    A moved request never counts as closing, so merge automation does not
    act on the target.
    """
    await _detach(db, request, issue_ref, "pull_request", pull_request_id, current_user, data.target_issue_ref)


@router.get(
    "/issues/{issue_ref}/allowed-statuses/",
    response_model=AllowedStatusesOut,
    tags=["workflow"],
)
async def get_allowed_statuses(
    issue_ref: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AllowedStatusesOut:
    """Return the list of status IDs the current user can transition this issue to."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)

    if current_user.is_admin:
        # Admin can transition to any status — return all status IDs
        from specivo.models.lookups import IssueStatus as IssueStatusModel

        result = await db.execute(select(IssueStatusModel.id).order_by(IssueStatusModel.position))
        all_ids = [row[0] for row in result.all()]
        return AllowedStatusesOut(allowed_status_ids=all_ids)

    role_ids = await _workflow_service._get_user_role_ids(db, current_user, issue.project_id)
    if not role_ids:
        return AllowedStatusesOut(allowed_status_ids=[])

    # Check if any transitions exist at all
    has_rules = await _workflow_service._has_any_transitions(db)
    if not has_rules:
        # No workflow rules — return all statuses (backward compat)
        from specivo.models.lookups import IssueStatus as IssueStatusModel

        result = await db.execute(select(IssueStatusModel.id).order_by(IssueStatusModel.position))
        all_ids = [row[0] for row in result.all()]
        return AllowedStatusesOut(allowed_status_ids=all_ids)

    allowed = await _workflow_service.get_allowed_statuses(db, issue.tracker_id, role_ids, issue.status_id)
    return AllowedStatusesOut(allowed_status_ids=allowed)


# ---------------------------------------------------------------------------
# Journal helpers
# ---------------------------------------------------------------------------


async def _journal_names(db: AsyncSession, user: User, journals: list[Journal]) -> ActivityLookups:
    """Names for the ids the journals' field changes hold, as the issue page gives them to *user*.

    An API key limited to some projects is shown names only from those
    (``specivo.services.api_key_scope``).
    """
    return await activity_lookup_maps(db, user, journals, people_by_login=False)


def _journal_attachment_out(attachment: Attachment) -> JournalAttachmentOut:
    """One file of a comment, with the URLs that serve it and its thumbnail."""
    return JournalAttachmentOut(
        id=attachment.id,
        filename=attachment.filename,
        content_type=attachment.content_type,
        filesize=attachment.filesize,
        created_at=attachment.created_at,
        download_url=prefixed(AttachmentService.download_url(attachment.id)),
        thumbnail_url=(
            prefixed(AttachmentService.thumbnail_url(attachment.id))
            if AttachmentService.has_thumbnail(attachment)
            else None
        ),
    )


def _journal_out(
    j: Journal,
    names: ActivityLookups,
    *,
    anonymous: bool = False,
    resolved_by_user: User | None = None,
    attachments: list[Attachment] | None = None,
) -> JournalOut:
    """Build a JournalOut from a Journal with eagerly-loaded relationships.

    Field changes are named, and left out, as the issue page does for the
    same reader (see :mod:`specivo.services.activity_lookups`): a parent
    change naming an issue the caller may not see is not returned, nor, for
    a caller without an account, any relation or parent change.
    """
    resolved_by = None
    if j.resolved_by_id is not None and resolved_by_user is not None:
        resolved_by = IdName(id=resolved_by_user.id, name=resolved_by_user.display_name)
    return JournalOut(
        id=j.id,
        sequence=j.sequence,
        issue_id=j.issue_id,
        user=IdName(id=j.user_id, name=j.user.display_name),
        notes=j.notes,
        is_private=j.is_private,
        details=[
            JournalDetailOut(
                id=d.id,
                property=d.property,
                prop_key=d.prop_key,
                old_value=d.old_value,
                new_value=d.new_value,
                old_name=names.name(d, d.old_value),
                new_name=names.name(d, d.new_value),
                field_name=names.field_label(d),
            )
            for d in j.details
            if not names.hides(d, anonymous=anonymous)
        ],
        reply_to_id=j.reply_to_id,
        is_resolved=j.is_resolved,
        resolved_by=resolved_by,
        resolved_at=j.resolved_at,
        resolved_summary=j.resolved_summary,
        attachments=[_journal_attachment_out(a) for a in attachments or []],
        edited_at=j.edited_at,
        edited_by_id=j.edited_by_id,
        created_at=j.created_at,
        updated_at=j.updated_at,
    )


# ---------------------------------------------------------------------------
# Journal endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/issues/{issue_ref}/journals/",
    response_model=JournalOut,
    status_code=status.HTTP_201_CREATED,
    tags=["journals"],
)
async def add_comment(
    issue_ref: str,
    data: AddCommentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> JournalOut:
    """Add a comment to an issue."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, "add_issue_notes", db):
        raise PermissionDeniedError("You do not have permission to comment on issues in this project")

    api_key_id: int | None = None

    journal = await _journal_service.add_comment(
        session=db,
        issue=issue,
        user=current_user,
        notes=data.notes,
        api_key_id=api_key_id,
        reply_to_id=data.reply_to_id,
    )
    journal = await _reload_journal(db, journal.id)
    await db.commit()  # commit before response to avoid reload race condition
    return _journal_out(journal, await _journal_names(db, current_user, [journal]))


async def _reload_journal(db: AsyncSession, journal_id: int) -> Journal:
    """The journal with its author and field changes loaded (populated afresh after a flush)."""
    result = await db.execute(
        select(Journal)
        .where(Journal.id == journal_id)
        .options(selectinload(Journal.user), selectinload(Journal.details))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _comment_files_form(request: Request) -> tuple[list[UploadFile], list[int]]:
    """The ``files`` and ``remove_attachment_ids`` fields of a multipart comment save."""
    form = await request.form()
    files = [f for f in form.getlist("files") if isinstance(f, StarletteUploadFile)]
    remove_ids: list[int] = []
    for raw in form.getlist("remove_attachment_ids"):
        if not isinstance(raw, str) or not raw.strip().isdigit():
            raise ValidationError(_("remove_attachment_ids must hold attachment ids."), field="remove_attachment_ids")
        remove_ids.append(int(raw))
    return cast("list[UploadFile]", files), remove_ids


@router.post(
    "/issues/{issue_ref}/journals/with-files/",
    response_model=JournalOut,
    status_code=status.HTTP_201_CREATED,
    tags=["journals"],
    openapi_extra={
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "notes": {"type": "string"},
                            "reply_to_id": {"type": "integer"},
                            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
                        },
                    }
                }
            },
            "required": True,
        }
    },
)
async def add_comment_with_files(
    issue_ref: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> JournalOut:
    """Add a comment with files to an issue (``multipart/form-data``).

    Fields: ``notes`` (Markdown, may be empty when files are sent),
    ``reply_to_id`` (optional) and ``files`` (repeated, up to 20). Takes
    ``add_issue_notes``. The comment and its files are saved together: a file
    refused by size or type fails the whole request (422) and nothing is
    kept. Each file is recorded in the comment's history entry.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, "add_issue_notes", db):
        raise PermissionDeniedError("You do not have permission to comment on issues in this project")

    form = await request.form()
    notes = form.get("notes")
    notes = notes if isinstance(notes, str) else ""
    raw_reply = form.get("reply_to_id")
    reply_to_id: int | None = None
    if isinstance(raw_reply, str) and raw_reply.strip():
        if not raw_reply.strip().isdigit():
            raise ValidationError(_("reply_to_id must be a comment id."), field="reply_to_id")
        reply_to_id = int(raw_reply)
    files, _remove = await _comment_files_form(request)

    save = None
    try:
        save = await _comment_service.create(
            db, issue, current_user, notes, files, reply_to_id=reply_to_id, request=request
        )
        journal = await _reload_journal(db, save.journal.id)
        await db.commit()
    except BaseException:
        if save is not None:
            _comment_service.discard_files(save.added)
        raise
    return _journal_out(journal, await _journal_names(db, current_user, [journal]), attachments=save.added)


@router.get(
    "/issues/{issue_ref}/journals/{journal_id}/",
    response_model=JournalOut,
    tags=["journals"],
)
async def get_comment(
    issue_ref: str,
    journal_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> JournalOut:
    """Get one comment of an issue, with its text as written and its files.

    A comment you may not read, or an entry that records field changes only,
    is 404. The comment editor loads the text it edits from here.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    journal = await _comment_service.get_comment(db, issue, journal_id, current_user)
    journal = await _reload_journal(db, journal.id)
    files = await _attachment_service.comment_attachments(db, [journal], current_user)
    return _journal_out(journal, await _journal_names(db, current_user, [journal]), attachments=files.get(journal.id))


@router.patch(
    "/issues/{issue_ref}/journals/{journal_id}/",
    response_model=JournalOut,
    tags=["journals"],
    openapi_extra={
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "notes": {"type": "string"},
                            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
                            "remove_attachment_ids": {"type": "array", "items": {"type": "integer"}},
                        },
                    }
                }
            },
            "required": True,
        }
    },
)
async def edit_comment(
    issue_ref: str,
    journal_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> JournalOut:
    """Edit a comment: its text, and the files attached to it (``multipart/form-data``).

    Fields, all optional: ``notes`` (the new text; leave it out to keep the
    text), ``files`` (files to add, repeated) and ``remove_attachment_ids``
    (repeated). Takes ``edit_notes``, or ``edit_own_notes`` on your own
    comment (403 otherwise); removing a file someone else attached takes
    ``edit_notes``. A comment you may not read is 404. The comment must keep
    text or a file (422). Added and removed files are recorded in the
    issue's history under their names.
    """
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    journal = await _comment_service.get_comment(db, issue, journal_id, current_user)
    if not await _comment_service.can_edit(db, current_user, journal):
        raise PermissionDeniedError(_("You do not have permission to edit this comment."))

    form = await request.form()
    raw_notes = form.get("notes")
    notes = raw_notes if isinstance(raw_notes, str) else None
    files, remove_ids = await _comment_files_form(request)

    save = None
    try:
        save = await _comment_service.edit(
            db,
            issue,
            journal,
            current_user,
            notes=notes,
            files=files,
            remove_attachment_ids=remove_ids,
            request=request,
        )
        await db.commit()
    except BaseException:
        if save is not None:
            _comment_service.discard_files(save.added)
        raise
    journal = await _reload_journal(db, journal_id)
    files_now = await _attachment_service.comment_attachments(db, [journal], current_user)
    return _journal_out(
        journal, await _journal_names(db, current_user, [journal]), attachments=files_now.get(journal.id)
    )


@router.post(
    "/issues/{issue_ref}/journals/{journal_id}/resolve/",
    response_model=JournalOut,
    tags=["journals"],
)
async def resolve_thread(
    issue_ref: str,
    journal_id: int,
    data: ResolveThreadRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
    _rl: None = Depends(rate_limit("resolve_toggle", max_requests=30, window_seconds=60)),
) -> JournalOut:
    """Mark a journal thread as resolved."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    can_resolve = (
        current_user.is_admin
        or issue.author_id == current_user.id
        or issue.assigned_to_id == current_user.id
        or await check_permission(current_user, issue.project_id, "edit_issues", db)
    )
    if not can_resolve:
        raise PermissionDeniedError("Only the author, assignee, or a user with edit permission can resolve")
    # Its notes are returned below, so a private journal must be readable.
    await _journal_service.get_readable(db, journal_id, issue.id, current_user)

    journal = await _journal_service.resolve_thread(
        session=db,
        journal_id=journal_id,
        issue_id=issue.id,
        user=current_user,
        summary=data.summary,
    )
    # Reload with details
    result = await db.execute(
        select(Journal)
        .where(Journal.id == journal.id)
        .options(selectinload(Journal.user), selectinload(Journal.details))
    )
    journal = result.scalar_one()

    await db.commit()  # commit before response to avoid reload race condition
    return _journal_out(journal, await _journal_names(db, current_user, [journal]), resolved_by_user=current_user)


@router.post(
    "/issues/{issue_ref}/journals/{journal_id}/unresolve/",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["journals"],
)
async def unresolve_thread(
    issue_ref: str,
    journal_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
    _rl: None = Depends(rate_limit("resolve_toggle", max_requests=30, window_seconds=60)),
) -> None:
    """Clear resolution on a journal thread."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    can_resolve = (
        current_user.is_admin
        or issue.author_id == current_user.id
        or issue.assigned_to_id == current_user.id
        or await check_permission(current_user, issue.project_id, "edit_issues", db)
    )
    if not can_resolve:
        raise PermissionDeniedError("Only the author, assignee, or a user with edit permission can resolve")
    await _journal_service.get_readable(db, journal_id, issue.id, current_user)

    await _journal_service.unresolve_thread(
        session=db,
        journal_id=journal_id,
        issue_id=issue.id,
        user=current_user,
    )


# ---------------------------------------------------------------------------
# Watcher endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/issues/{issue_ref}/watchers/",
    status_code=status.HTTP_201_CREATED,
    tags=["watchers"],
)
async def watch_issue(
    issue_ref: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Subscribe the current user to an issue."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    await _watcher_service.watch(db, issue, current_user)
    await db.commit()  # commit before response to avoid reload race condition
    return {"watched": True}


@router.delete(
    "/issues/{issue_ref}/watchers/",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["watchers"],
)
async def unwatch_issue(
    issue_ref: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Unsubscribe the current user from an issue."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    await _watcher_service.unwatch(db, issue, current_user)
    await db.commit()  # commit before response to avoid reload race condition


@router.get(
    "/issues/{issue_ref}/watchers/",
    response_model=list[WatcherOut],
    tags=["watchers"],
)
async def list_watchers(
    issue_ref: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[WatcherOut]:
    """List users watching an issue."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    watcher_users = await _watcher_service.list_watchers(db, issue, viewer=current_user)
    return [
        WatcherOut(
            id=u.id,
            login=u.login,
            display_name=u.display_name,
        )
        for u in watcher_users
    ]


# ---------------------------------------------------------------------------
# Reaction endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/issues/{issue_ref}/journals/{journal_id}/reactions/{emoji}/",
    status_code=status.HTTP_200_OK,
    tags=["reactions"],
)
async def toggle_reaction(
    issue_ref: str,
    journal_id: int,
    emoji: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
    _rl: None = Depends(rate_limit("reaction_toggle", max_requests=60, window_seconds=60)),
) -> dict:
    """Toggle an emoji reaction on a journal entry."""
    issue = await _service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue.project_id, "view_issues", db):
        raise PermissionDeniedError("You do not have permission to react in this project")
    await _journal_service.get_readable(db, journal_id, issue.id, current_user)

    added = await _reaction_svc.toggle_reaction(db, journal_id, current_user.id, emoji)
    return {"added": added, "emoji": emoji}
