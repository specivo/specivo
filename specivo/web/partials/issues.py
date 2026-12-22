"""Htmx partials for issue pages — return HTML fragments, not full pages."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.sql_ids import id_in
from specivo.models.attachment import Attachment
from specivo.models.project import Project
from specivo.services import decision_detail, evidence_trail
from specivo.services.activity_lookups import activity_lookup_maps
from specivo.services.attachment_service import AttachmentService
from specivo.services.issue_list_filters import parse_assignee, parse_id, parse_version
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.project_service import ProjectService
from specivo.services.reaction_service import ReactionService
from specivo.services.wiki_link_keys import resolve_wiki_link_keys
from specivo.web.comment_files import comment_files_context
from specivo.web.deps import get_current_user_optional, get_templates, login_redirect
from specivo.web.issue_schedule import bulk_dates_for
from specivo.web.pagination import LIST_PAGING, Paging
from specivo.web.thread_tree import build_thread_tree

if TYPE_CHECKING:
    from specivo.models.issue import Issue
    from specivo.models.user import User

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)

_attachment_svc = AttachmentService()
_issue_svc = IssueService()
_journal_svc = JournalService()
_project_svc = ProjectService()
_reaction_svc = ReactionService()


async def _issue_project(db: AsyncSession, issue: Issue) -> Project:
    """The issue's project: from the identity map when it was loaded with the issue, else read by id."""
    project = await db.get(Project, issue.project_id)
    if project is None:
        raise NotFoundError(f"Project {issue.project_id} not found")
    return project


@router.get("/issues/table/", response_class=HTMLResponse)
async def issue_table_partial(  # noqa: PLR0913
    request: Request,
    project_key: str = Query(...),
    db: AsyncSession = DB_SESSION,
    status: str = Query("open"),
    tracker_id: str = Query(""),
    assigned_to_id: str = Query(""),
    priority_id: str = Query(""),
    tag_id: str = Query(""),
    fixed_version_id: str = Query(""),
    sort: str = Query("created_at:desc"),
    paging: Paging = Depends(LIST_PAGING),
) -> Response:
    """Return issue table rows as an HTML fragment for htmx swapping."""
    from specivo.core.utils import safe_int

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)

    try:
        project = await _project_svc.get_by_key(db, project_key)
        await _project_svc.require_project_access(db, project, user)
    except NotFoundError:
        return HTMLResponse("<tr><td colspan='7'>Project not found</td></tr>", status_code=404)

    filters: dict = {"status": status}
    if safe_int(tracker_id) is not None:
        filters["tracker_id"] = safe_int(tracker_id)
    assignee = parse_assignee(assigned_to_id, me_id=user.id)
    if assignee is not None:
        filters["assigned_to_id"] = assignee
    if safe_int(priority_id) is not None:
        filters["priority_id"] = safe_int(priority_id)
    if parse_id(tag_id) is not None:
        filters["tag_id"] = parse_id(tag_id)
    version = parse_version(fixed_version_id)
    if version is not None:
        filters["version_id"] = version

    page = await _issue_svc.list_issues(
        db,
        project_id=project.id,
        filters=filters,
        sort=sort,
        offset=paging.offset,
        limit=paging.limit,
        user=user,
    )
    issues, total = page.items, page.total

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/_table_rows.html",
        context={
            "bulk_dates": await bulk_dates_for(db, user, project.id),
            "issues": issues,
            "total": total,
            "project": project,
            "user": user,
            "paging": paging,
        },
    )


@router.get("/issues/{issue_ref}/activity/", response_class=HTMLResponse)
async def issue_activity_partial(
    issue_ref: str,
    request: Request,
    activity_page: int | None = Query(None, ge=1),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Return the activity/journal list as an HTML fragment for htmx swapping."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)

    try:
        issue = await _issue_svc.get_by_display_key(db, issue_ref, user=user)
    except NotFoundError:
        return HTMLResponse("<p>Issue not found</p>", status_code=404)

    from specivo.web.issue_activity import activity_window

    # Only the page shown is read, as on the issue page.
    window = await activity_window(db, user, issue, activity_page)
    journals = window["journals"]
    thread_tree = build_thread_tree(journals)
    # Bare filenames in comments resolve against the issue's own visible attachments.
    attachment_map = await _attachment_svc.build_issue_attachment_map(db, issue.id, user, issue_visible=True)

    # Load emoji reactions for the journals on the page
    journal_ids = [j.id for j in journals]
    reactions_by_journal_raw = await _reaction_svc.list_reactions_bulk(db, journal_ids, user.id) if journal_ids else {}
    reactions_by_journal = {
        jid: [{"emoji": r.emoji, "count": r.count, "reacted_by_me": r.reacted_by_me} for r in groups]
        for jid, groups in reactions_by_journal_raw.items()
    }

    # The project for the member list (loaded with the issue: no query)
    project = await _issue_project(db, issue)
    members = await _project_svc.list_members(db, project)

    # Names for the ids the field changes hold, as the issue page builds them.
    lookup_maps = await activity_lookup_maps(
        db,
        user,
        journals,
        members=members,
        sprint_id=issue.sprint_id,
    )

    comment_files = await comment_files_context(db, user, issue.project_id, journals)
    # Where [[KEY:Page]] links in the comments go for this reader, as on the issue page.
    wiki_link_keys = await resolve_wiki_link_keys(db, user, *[j.notes for j in journals])
    can_record_decision = await decision_detail.can_record(db, user, project)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/_activity.html",
        context={
            "can_record_decision": can_record_decision,
            **comment_files,
            "wiki_link_keys": wiki_link_keys,
            "issue": issue,
            "journals": journals,
            "thread_tree": thread_tree,
            "trail_journal_ids": await evidence_trail.journal_ids(db, user, issue.project_id, journals),
            "user": user,
            "lookup_maps": lookup_maps,
            "reactions_by_journal": reactions_by_journal,
            "attachment_map": attachment_map,
            "activity_page": window["activity_page"],
            "activity_per_page": window["activity_per_page"],
            "activity_total_pages": window["activity_total_pages"],
            "activity_total": window["activity_total"],
            "activity_per_page_options": window["activity_per_page_options"],
            "newest_journal_id": window["newest_journal_id"],
        },
    )


@router.get("/issues/{issue_ref}/attachments/", response_class=HTMLResponse)
async def issue_attachments_partial(
    issue_ref: str,
    request: Request,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Return the attachments tab content as an HTML fragment for htmx.

    Lazy-loaded on first click of the Attachments tab in the issue detail page
    so the main page render skips the attachments SELECT entirely.
    """

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)

    try:
        issue = await _issue_svc.get_by_display_key(db, issue_ref, user=user)
    except NotFoundError:
        return HTMLResponse("<p>Issue not found</p>", status_code=404)

    # Enforce project access (mirrors issue_detail permission model); the
    # project was loaded with the issue.
    try:
        await _project_svc.require_project_access(db, await _issue_project(db, issue), user)
    except NotFoundError:
        return HTMLResponse("<p>Project not found</p>", status_code=404)

    attachments = await _issue_svc.list_attachments(db, issue.id)

    # The files of the issue's comments are listed too, each labelled with its
    # comment: those the reader may open (no private note's, unless admin).
    journals = await _journal_svc.list_for_issue(
        db,
        issue.id,
        include_private=await _journal_svc.can_view_private_notes(db, user, issue.project_id),
        own_private_of=user.id,
    )
    sequence_of = {j.id: j.sequence for j in journals}
    comment_files = await _attachment_svc.comment_attachments(db, journals, user)
    if comment_files:
        ids = [a.id for files in comment_files.values() for a in files]
        loaded = await db.execute(
            select(Attachment).where(id_in(Attachment.id, ids)).options(selectinload(Attachment.author))
        )
        attachments = [*attachments, *loaded.scalars().all()]
        attachments.sort(key=lambda a: (a.created_at, a.id), reverse=True)

    # Rendered with ``| tojson`` in the template, which escapes ``<``, ``>``
    # and ``&``: file names and display names are user input.
    issue_attachments = [
        {
            "id": att.id,
            "filename": att.filename,
            "content_type": att.content_type or "application/octet-stream",
            "filesize": att.filesize,
            "author": {
                "id": att.author_id,
                "name": att.author.display_name or att.author.login,
            },
            "created_at": att.created_at.isoformat() if att.created_at else None,
            "comment": (
                {"journal_id": att.container_id, "sequence": sequence_of.get(att.container_id)}
                if att.container_type == "Journal"
                else None
            ),
        }
        for att in attachments
    ]

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/_tab_attachments.html",
        context={
            "issue": issue,
            "issue_attachments": issue_attachments,
            "user": user,
            # The upload zone shows only to those the upload endpoint accepts.
            "can_attach": await _attachment_svc.can_attach_to_container(db, user, "Issue", issue.id),
        },
    )


@router.get("/issues/{issue_ref}/time/", response_class=HTMLResponse)
async def issue_time_partial(
    issue_ref: str,
    request: Request,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The Time tab's list of entries, loaded when the tab is first opened.

    The same rules as the issue page: a signed-in reader who may see the
    issue, holding ``view_time_entries`` in its project; the entries are those
    they may read. Anyone else gets 404, as for an issue they cannot see.
    """
    from fastapi import HTTPException

    from specivo.services.permission_service import Permission, check_permission
    from specivo.services.time_entry_service import TimeEntryService
    from specivo.web.deps import readable_issue

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    not_found = HTMLResponse("<p>Issue not found</p>", status_code=404)
    if user.is_anonymous:
        return not_found
    try:
        project, issue = await readable_issue(db, user, issue_ref)
    except HTTPException:
        return not_found
    if not await check_permission(user, project.id, Permission.VIEW_TIME_ENTRIES, db):
        return not_found
    time_entries = await TimeEntryService().list_for_issue(db, issue.id, project, user)
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/_tab_time.html",
        context={
            "user": user,
            "issue": issue,
            "time_entries": time_entries,
            "time_logged": sum((te.hours for te in time_entries if not te.is_agent_logged), Decimal(0)),
            "agent_time_logged": sum((te.hours for te in time_entries if te.is_agent_logged), Decimal(0)),
        },
    )


@router.get("/issues/{issue_ref}/agent-time/", response_class=HTMLResponse)
async def issue_agent_time_partial(
    issue_ref: str,
    request: Request,
    response: Response,
    db: AsyncSession = DB_SESSION,
    sub: str = Query(""),
) -> Response:
    """The Time tab's "Agent time (measured)" block, loaded when the tab is first opened.

    Measured agent time is a property of AI usage entries, so the AI usage
    rules apply, not the time-entry ones: a signed-in reader who may see the
    issue and is offered its AI usage tab (``view_ai_usage`` or
    ``log_ai_usage``); anyone else gets 404. ``sub=0`` counts this issue
    only. Spends one AI report from the reader's budget, like the AI usage tab.
    """
    from fastapi import HTTPException

    from specivo.core.ai_report_limits import enforce_ai_report_rate_limit
    from specivo.web.deps import readable_issue
    from specivo.web.pages.ai_issue_usage import agent_time_block, can_open_ai_usage

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    not_found = HTMLResponse("<p>Issue not found</p>", status_code=404)
    if user.is_anonymous:
        return not_found
    try:
        project, issue = await readable_issue(db, user, issue_ref)
    except HTTPException:
        return not_found
    if not await can_open_ai_usage(db, user, project):
        return not_found
    await enforce_ai_report_rate_limit(request, response, user)
    context = await agent_time_block(db, user, project, issue, sub)
    return get_templates().TemplateResponse(
        request, "pages/issues/_tab_time_agent.html", context={"user": user, **context}
    )


async def _development_reader(request: Request, db: AsyncSession, issue_ref: str) -> tuple[User, Issue] | Response:
    """The signed-in reader and the issue, or the response that refuses them.

    Like the REST endpoint: the issue must be visible to the reader and they
    need ``view_issues`` in its project; anything else is 404. A visitor
    without an account never gets development activity.
    """
    from specivo.services.permission_service import Permission, check_permission

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    try:
        issue = await _issue_svc.get_by_display_key(db, issue_ref, user=user)
    except NotFoundError:
        return HTMLResponse("<p>Issue not found</p>", status_code=404)
    if not await check_permission(user, issue.project_id, Permission.VIEW_ISSUES, db):
        return HTMLResponse("<p>Issue not found</p>", status_code=404)
    return user, issue


@router.get("/issues/{issue_ref}/development/", response_class=HTMLResponse)
async def issue_development_partial(
    issue_ref: str,
    request: Request,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The whole Development tab body: summary and the first page of the timeline.

    Loaded again after a commit or pull request is detached or moved. The
    tab's count in the tab row is updated with it (an out-of-band swap).
    """
    from specivo.web.issue_development import can_edit_development, development_context, load_development

    resolved = await _development_reader(request, db, issue_ref)
    if isinstance(resolved, Response):
        return resolved
    user, issue = resolved
    project = await _issue_project(db, issue)
    development = await load_development(db, issue)
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/_development.html",
        context={
            "user": user,
            "issue": issue,
            "project": project,
            "dev_count_oob": True,
            **development_context(development, can_edit=await can_edit_development(db, user, project.id)),
        },
    )


@router.get("/issues/{issue_ref}/development/timeline/", response_class=HTMLResponse)
async def issue_development_timeline_partial(
    issue_ref: str,
    request: Request,
    kinds: list[str] = Query(default=[]),
    page: int = Query(1, ge=1, le=500),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The Development tab's timeline of *kinds* (all when none).

    On page 1 the whole timeline block with its filter (a filter change);
    further on only that page's entries and the next "Show more" (appended).
    """
    from specivo.web.issue_development import (
        DEVELOPMENT_TAB_PAGE_SIZE,
        can_edit_development,
        development_context,
        load_development,
        selected_kinds,
    )

    resolved = await _development_reader(request, db, issue_ref)
    if isinstance(resolved, Response):
        return resolved
    user, issue = resolved
    project = await _issue_project(db, issue)
    chosen = selected_kinds(kinds)
    development = await load_development(db, issue, kinds=chosen, offset=(page - 1) * DEVELOPMENT_TAB_PAGE_SIZE)
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/issues/_development_timeline.html" if page == 1 else "pages/issues/_development_items.html",
        context={
            "user": user,
            "issue": issue,
            "project": project,
            **development_context(development, kinds=chosen, can_edit=await can_edit_development(db, user, project.id)),
        },
    )


@router.post("/issues/{issue_ref}/docs-hint/", response_class=HTMLResponse)
async def issue_docs_hint_action(request: Request, issue_ref: str, db: AsyncSession = DB_SESSION) -> Response:
    """Link the chosen page to an issue or dismiss its documentation finding."""
    from specivo.core.exceptions import AppError
    from specivo.services.knowledge_health_report import dismiss
    from specivo.services.knowledge_health_rules import RESOLVED_WITHOUT_DOCS
    from specivo.services.typed_link_service import link_documentation
    from specivo.web.partials.typed_links import _refusal

    user_obj = await get_current_user_optional(request, db)
    if user_obj is None:
        return login_redirect(request)
    user = cast("User", user_obj)
    issue = await _issue_svc.get_by_display_key(db, issue_ref, user=user)
    form = await request.form()
    op = form.get("op")
    if op == "dismiss":
        await dismiss(db, user, await _issue_project(db, issue), RESOLVED_WITHOUT_DOCS, issue.display_key)
    elif op == "link":
        try:
            async with db.begin_nested():
                await link_documentation(db, user, issue, str(form.get("page_ref") or "")[:300], request)
        except (AppError, ValueError) as exc:
            return get_templates().TemplateResponse(
                request, "pages/issues/_docs_link_hint.html", {"issue": issue, "docs_link_error": _refusal(exc)}
            )
    else:
        return HTMLResponse(status_code=400)
    return HTMLResponse("")
