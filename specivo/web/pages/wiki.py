"""Web wiki pages: index, show, edit, history, create."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import ConflictError, NotFoundError
from specivo.services import decision_detail, evidence_trail, search_impressions, wiki_sidebar
from specivo.services.attachment_service import AttachmentService
from specivo.services.entity_link_types import WIKI_PAGE
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, check_module_permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.tag_service import TagService
from specivo.services.wiki_link_keys import resolve_wiki_link_keys
from specivo.services.wiki_service import WikiService
from specivo.web.deps import (
    ProjectForReader,
    WebUser,
    get_current_user_optional,
    get_templates,
    get_web_reader,
    login_redirect,
    redirect_to,
    refuse_anonymous_web,
)

if TYPE_CHECKING:
    from specivo.models.user import User

router = APIRouter(tags=["web-wiki"], include_in_schema=False)

_project_svc = ProjectService()
_wiki_svc = WikiService()
_attachment_svc = AttachmentService()
_tag_svc = TagService()
_issue_svc = IssueService()


# Result codes a redirect may pass back to the page list and the trash.
_INDEX_NOTICES = frozenset({"deleted"})
_TRASH_NOTICES = frozenset({"restored"})
_TRASH_ERRORS = frozenset({"slug_taken"})


def _wiki_tags_to_dicts(tags: list) -> list[dict]:
    """Serialize Tag ORM objects to plain dicts for templates / x-data injection."""
    return [{"id": t.id, "name": t.name, "color": t.color} for t in tags]


@router.get("/projects/{project_key}/wiki/", response_class=HTMLResponse)
async def wiki_index(
    project_key: str,
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the wiki home page, or redirect to it after auto-creation.

    On the anonymous surface only because it is a redirect: without it the
    "Wiki" link on a project people are allowed to read would send them to the
    login screen. It loads nothing and, for a visitor without an account,
    writes nothing — the home-page creation below is gated on ``manage_wiki``,
    which the anonymous ceiling can never grant.
    """
    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)

    from specivo.core.exceptions import AnonymousAccessDeniedError

    try:
        project = await _project_svc.get_readable_by_key(db, project_key, user)
    except AnonymousAccessDeniedError:
        return refuse_anonymous_web(request)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Project not found")  # noqa: B904

    if user.is_anonymous and not await check_module_permission(db, user, project.id, Permission.VIEW_WIKI):
        # Reaching the project is not enough: one opted in to issues alone
        # refuses the wiki exactly as a project that does not exist does.
        return refuse_anonymous_web(request)

    # Create a missing Home page, but only for someone who may edit the wiki:
    # a GET by a reader must never write.
    if await check_module_permission(db, user, project.id, Permission.MANAGE_WIKI):
        await _wiki_svc.ensure_home_page(db, project.id, user)

    return redirect_to(
        f"/projects/{project_key}/wiki/home/",
        status_code=302,
    )


@router.get("/projects/{project_key}/wiki/pages/", response_class=HTMLResponse)
async def wiki_all_pages(
    project_key: str,
    request: Request,
    notice: str = Query(""),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the wiki page listing all pages."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)

    try:
        project = await _project_svc.get_by_key(db, project_key)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Project not found")  # noqa: B904
    await _project_svc.require_project_access(db, project, user)

    if not await check_module_permission(db, user, project.id, "view_wiki", request=request):
        raise HTTPException(status_code=403, detail="Permission denied")

    pages = await _wiki_svc.list_pages(db, project.id)
    can_manage = await check_permission(user, project.id, "manage_wiki", db)
    # Deleting a page and opening the trash (to restore one) need the same permission.
    can_delete = await check_permission(user, project.id, "delete_wiki_pages", db)

    page_tree = _wiki_svc.build_page_tree(pages)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/index.html",
        context={
            "user": user,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "pages": pages,
            "page_tree": page_tree,
            "can_manage_wiki": can_manage,
            "can_delete_wiki": can_delete,
            "notice": notice if notice in _INDEX_NOTICES else "",
        },
    )


@router.get("/projects/{project_key}/wiki/new/", response_class=HTMLResponse)
async def wiki_new(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    parent: int | None = Query(None),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the wiki page creation form."""

    if not await check_module_permission(db, user, project.id, "manage_wiki", request=request):
        raise HTTPException(status_code=403, detail="Permission denied")

    pages = await _wiki_svc.list_pages(db, project.id)

    page_tree = _wiki_svc.build_page_tree(pages)

    # Resolve parent_id to slug for pre-selecting the tree picker
    preselect_parent_slug = ""
    preselect_parent_title = ""
    if parent is not None:
        for p in pages:
            if p.id == parent:
                preselect_parent_slug = p.slug
                preselect_parent_title = p.title
                break

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/edit.html",
        context={
            "user": user,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "wiki_page": None,
            "content": None,
            "pages": pages,
            "page_tree": page_tree,
            "mode": "create",
            "preselect_parent_slug": preselect_parent_slug,
            "preselect_parent_title": preselect_parent_title,
        },
    )


@router.get("/projects/{project_key}/wiki/trash/", response_class=HTMLResponse)
async def wiki_trash(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    notice: str = Query(""),
    error: str = Query(""),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the wiki trash (deleted pages) view."""

    if not await check_module_permission(db, user, project.id, "delete_wiki_pages"):
        raise HTTPException(status_code=403, detail="Permission denied")

    deleted_pages = await _wiki_svc.list_deleted_pages(db, project.id)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/trash.html",
        context={
            "user": user,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "deleted_pages": deleted_pages,
            "notice": notice if notice in _TRASH_NOTICES else "",
            "error": error if error in _TRASH_ERRORS else "",
        },
    )


@router.post("/projects/{project_key}/wiki/{slug}/delete/", response_class=HTMLResponse)
async def wiki_delete(
    project_key: str,
    slug: str,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Handle wiki page deletion (form POST)."""

    if not await check_module_permission(db, user, project.id, "delete_wiki_pages"):
        raise HTTPException(status_code=403, detail="Permission denied")

    page, _ = await _wiki_svc.get_page(db, project.id, slug)

    form = await request.form()
    # Unticked, the page's subpages stay and move up to its parent.
    cascade = form.get("cascade_children") == "true"
    await _wiki_svc.delete_page(db, page.id, deleted_by=user, cascade_children=cascade)

    return redirect_to(
        f"/projects/{project_key}/wiki/pages/?notice=deleted",
        status_code=302,
    )


@router.post("/projects/{project_key}/wiki/trash/{page_id}/restore/", response_class=HTMLResponse)
async def wiki_restore(
    project_key: str,
    page_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Restore a soft-deleted wiki page."""

    if not await check_module_permission(db, user, project.id, "delete_wiki_pages"):
        raise HTTPException(status_code=403, detail="Permission denied")

    try:
        await _wiki_svc.restore_page(db, page_id, project_id=project.id, actor=user)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Deleted wiki page not found") from None
    except ConflictError:
        # A live page has taken the slug since: nothing was restored.
        return redirect_to(f"/projects/{project_key}/wiki/trash/?error=slug_taken", status_code=302)

    return redirect_to(
        f"/projects/{project_key}/wiki/trash/?notice=restored",
        status_code=302,
    )


@router.get("/projects/{project_key}/wiki/{slug}/", response_class=HTMLResponse)
async def wiki_show(
    project_key: str,
    slug: str,
    request: Request,
    reader: object | None = Depends(get_web_reader, scope="function"),
    tree_children: bool = Query(False),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render a wiki page with its content.

    Reading one page is the whole of the wiki an anonymous visitor may reach:
    not the page list, the history, a diff, an old version or the trash. Each
    of those is a separate route and none of them uses ``get_web_reader``.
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

    if anonymous:
        # One refusal for every reason: a project opted in to issues alone and
        # a page that does not exist answer exactly as a missing project does,
        # rather than with the 403/404 the signed-in path uses.
        if not await check_module_permission(db, user, project.id, Permission.VIEW_WIKI):
            return refuse_anonymous_web(request)
    elif not await check_module_permission(db, user, project.id, "view_wiki", request=request):
        raise HTTPException(status_code=403, detail="Permission denied")

    try:
        page, content = await _wiki_svc.get_page(db, project.id, slug)
    except NotFoundError:
        if anonymous:
            return refuse_anonymous_web(request)
        # Only an editor gets a missing Home page created; a reader's GET never writes.
        if (
            not tree_children
            and slug == "home"
            and await check_permission(user, project.id, Permission.MANAGE_WIKI, db)
        ):
            await _wiki_svc.ensure_home_page(db, project.id, user)
            page, content = await _wiki_svc.get_page(db, project.id, slug)
        else:
            raise HTTPException(status_code=404, detail="Wiki page not found")  # noqa: B904

    can_manage = False if anonymous else await check_permission(user, project.id, "manage_wiki", db)
    if tree_children:
        return get_templates().TemplateResponse(
            request,
            "pages/wiki/_tree_children.html",
            context={
                "project": project,
                "tree_pages": await wiki_sidebar.children(db, page),
                "can_manage_wiki": can_manage,
            },
        )

    await search_impressions.record_open(
        db,
        user,
        request.query_params.get("sid"),
        request.query_params.get("sr"),
        refs=(f"wiki:{page.id}", f"wiki_page:{page.id}"),
    )
    can_delete = False if anonymous else await check_permission(user, project.id, "delete_wiki_pages", db)
    sidebar = await wiki_sidebar.sidebar(db, page, count_descendants=can_delete and page.slug != "home")

    if anonymous:
        # Attachments are outside the anonymous scope altogether — the API
        # drops them from every response, and the endpoint that serves a file
        # is not on either allowlist, so listing them would only produce names
        # and links that refuse. The inline-image map goes with them.
        attachments_json: list[dict] = []
        attachment_map: dict = {}
        # Tags are project vocabulary, which is not part of what a project
        # opts in to.
        wiki_tags: list[dict] = []
    else:
        # Load attachments for the wiki page (serialized for Alpine.js)
        raw_attachments = await _attachment_svc.list_for_container(db, "WikiPage", page.id)
        attachments_json = [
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
            }
            for att in raw_attachments
        ]

        # Project-wide filename → download URL map for inline image resolution,
        # limited to the attachments this reader may open.
        attachment_map = await _attachment_svc.build_project_attachment_map(db, project, user)

        wiki_tags = _wiki_tags_to_dicts(await _tag_svc.tags_for_wiki_page(db, page.id))

    # Only KEY-123 references to issues the reader may see are linked
    # (anonymous visitors by the anonymous rules); any other renders like an
    # unknown key, so the page does not tell the reader a hidden issue exists.
    known_issue_refs = await _issue_svc.resolve_known_issue_refs(db, user, content.text)
    # And [[KEY:Page]] links to a wiki the reader may not read look like links to a missing page.
    wiki_link_keys = await resolve_wiki_link_keys(db, user, content.text)
    from specivo.web.pages.knowledge_health import stale_banner

    stale_page_reason = await stale_banner(db, project, user, page.id, can_manage=can_manage)
    decisions = await decision_detail.item_context(db, user, project, (WIKI_PAGE, page.id))

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/show.html",
        context={
            "user": user,
            "anonymous": anonymous,
            "anon_can_view_issues": (
                await check_permission(user, project.id, Permission.VIEW_ISSUES, db) if anonymous else False
            ),
            "anon_can_view_wiki": anonymous,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "wiki_page": page,
            "content": content,
            "page_tree": sidebar.branches,
            "expanded_ids": sidebar.expanded_ids,
            "page_count": sidebar.page_count,
            "can_manage_wiki": can_manage,
            # The Home page cannot be deleted, so it offers no Delete action.
            "can_delete_page": can_delete and page.slug != "home",
            "can_delete_wiki": can_delete,
            "descendant_count": sidebar.descendant_count,
            "parent_title": sidebar.parent_title,
            "attachments": attachments_json,
            "attachment_map": attachment_map,
            "wiki_tags": wiki_tags,
            "known_issue_refs": known_issue_refs,
            "wiki_link_keys": wiki_link_keys,
            "stale_page_reason": stale_page_reason,
            **decisions,
        },
    )


@router.get("/projects/{project_key}/wiki/{slug}/edit/", response_class=HTMLResponse)
async def wiki_edit(
    slug: str,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the wiki page edit form."""

    if not await check_module_permission(db, user, project.id, "manage_wiki", request=request):
        raise HTTPException(status_code=403, detail="Permission denied")

    try:
        page, content = await _wiki_svc.get_page(db, project.id, slug)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Wiki page not found")  # noqa: B904

    all_pages = await _wiki_svc.list_pages(db, project.id)

    page_tree = _wiki_svc.build_page_tree(all_pages)

    # Current parent slug/title for the tree picker
    current_parent_slug = ""
    current_parent_title = ""
    if page.parent_id is not None:
        for p in all_pages:
            if p.id == page.parent_id:
                current_parent_slug = p.slug
                current_parent_title = p.title
                break

    wiki_tags = _wiki_tags_to_dicts(await _tag_svc.tags_for_wiki_page(db, page.id))

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/edit.html",
        context={
            "user": user,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "wiki_page": page,
            "content": content,
            "pages": all_pages,
            "page_tree": page_tree,
            "mode": "edit",
            "preselect_parent_slug": current_parent_slug,
            "preselect_parent_title": current_parent_title,
            "wiki_tags": wiki_tags,
        },
    )


@router.get("/projects/{project_key}/wiki/{slug}/diff/", response_class=HTMLResponse)
async def wiki_diff(
    slug: str,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    from_version: int = 1,
    to_version: int = 2,
) -> Response:
    """Render a side-by-side diff between two wiki page versions."""
    from difflib import unified_diff

    if not await check_module_permission(db, user, project.id, "view_wiki", request=request):
        raise HTTPException(status_code=403, detail="Permission denied")

    try:
        page, _ = await _wiki_svc.get_page(db, project.id, slug)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Wiki page not found")  # noqa: B904

    try:
        content_from = await _wiki_svc.get_page_version(db, page.id, from_version)
        content_to = await _wiki_svc.get_page_version(db, page.id, to_version)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Version not found")  # noqa: B904

    # Generate unified diff lines
    from_lines = (content_from.text or "").splitlines(keepends=True)
    to_lines = (content_to.text or "").splitlines(keepends=True)
    diff_lines = list(
        unified_diff(
            from_lines,
            to_lines,
            fromfile=f"Version {from_version}",
            tofile=f"Version {to_version}",
            lineterm="",
        )
    )

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/diff.html",
        context={
            "user": user,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "wiki_page": page,
            "from_version": from_version,
            "to_version": to_version,
            "diff_lines": diff_lines,
        },
    )


@router.get("/projects/{project_key}/wiki/{slug}/history/", response_class=HTMLResponse)
async def wiki_history(
    slug: str,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the wiki page history (all versions)."""

    if not await check_module_permission(db, user, project.id, "view_wiki", request=request):
        raise HTTPException(status_code=403, detail="Permission denied")

    try:
        page, content = await _wiki_svc.get_page(db, project.id, slug)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Wiki page not found")  # noqa: B904

    versions = await _wiki_svc.get_page_history(db, page.id)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/wiki/history.html",
        context={
            "user": user,
            "active_page": "wiki",
            "active_project": project,
            "project": project,
            "wiki_page": page,
            "content": content,
            "versions": versions,
            "trail_version_ids": await evidence_trail.wiki_version_ids(db, user, project.id, versions),
        },
    )
