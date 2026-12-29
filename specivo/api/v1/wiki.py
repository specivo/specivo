"""Wiki API — CRUD, versioning, rename with redirects."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, PermissionDeniedError
from specivo.core.security import get_current_user, get_reader
from specivo.models.user import User
from specivo.models.wiki import WikiContent, WikiPage
from specivo.schemas.common import IdName
from specivo.schemas.wiki import (
    WikiContentVersionOut,
    WikiGraphEdge,
    WikiGraphNode,
    WikiGraphResponse,
    WikiLinkSuggestion,
    WikiPageCreate,
    WikiPageListResponse,
    WikiPageOut,
    WikiPageRename,
    WikiPageUpdate,
    WikiPageWithContent,
    WikiTrashListResponse,
    WikiVersionListItem,
    WikiVersionsResponse,
    page_with_content,
)
from specivo.services import agent_read_guard, agent_write_guard
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.permission_service import Permission, check_module_permission, check_permission, is_module_enabled
from specivo.services.project_service import ProjectService
from specivo.services.wiki_link_autocomplete import suggest_wiki_links
from specivo.services.wiki_service import WikiPageSummary, WikiService

router = APIRouter(tags=["wiki"])
_service = WikiService()
_link_service = EntityLinkService()
_project_service = ProjectService()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _wiki_module_enabled(project_id: int, db: AsyncSession) -> bool:
    """Return True if the wiki module is enabled for the project.

    Split out from :func:`_require_wiki_module` because the anonymous read
    path needs the answer without the 403: telling a stranger that the wiki
    is switched off would confirm the project exists.
    """
    return await is_module_enabled(db, project_id, "wiki")


async def _require_wiki_module(project_id: int, db: AsyncSession) -> None:
    """Raise 403 if the wiki module is not enabled for the project."""
    if not await _wiki_module_enabled(project_id, db):
        raise PermissionDeniedError("Wiki module is not enabled for this project")


async def _require_view_wiki(user: User, project_id: int, db: AsyncSession) -> None:
    """Raise 403 if the user lacks view_wiki permission."""
    if not await check_permission(user, project_id, "view_wiki", db):
        raise PermissionDeniedError("You do not have permission to view wiki pages")


async def _require_manage_wiki(user: User, project_id: int, db: AsyncSession) -> None:
    """Raise 403 if the user lacks manage_wiki permission."""
    if not await check_permission(user, project_id, "manage_wiki", db):
        raise PermissionDeniedError("You do not have permission to manage wiki pages")


async def _require_delete_wiki(user: User, project_id: int, db: AsyncSession) -> None:
    """Raise 403 if the user lacks delete_wiki_pages permission."""
    if not await check_permission(user, project_id, "delete_wiki_pages", db):
        raise PermissionDeniedError("You do not have permission to delete wiki pages")


def _page_with_content(page: WikiPage, content: WikiContent) -> WikiPageWithContent:
    """Build a WikiPageWithContent response from models."""
    return page_with_content(page, content, content.author)


def _page_out(page: WikiPage | WikiPageSummary) -> WikiPageOut:
    return WikiPageOut(
        id=page.id,
        title=page.title,
        slug=page.slug,
        parent_id=page.parent_id,
        protected=page.protected,
        lock_version=page.lock_version,
        created_at=page.created_at,
        updated_at=page.updated_at,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{project_key}/wiki/",
    response_model=WikiPageListResponse,
)
async def list_wiki_pages(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> WikiPageListResponse:
    """List all wiki pages for a project."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_view_wiki(current_user, project.id, db)

    pages = await _service.list_pages(db, project.id)
    return WikiPageListResponse(items=[_page_out(p) for p in pages])


@router.post(
    "/projects/{project_key}/wiki/",
    response_model=WikiPageWithContent,
    status_code=status.HTTP_201_CREATED,
)
async def create_wiki_page(
    project_key: str,
    data: WikiPageCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiPageWithContent:
    """Create a new wiki page."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_manage_wiki(current_user, project.id, db)

    page, content = await _service.create_page(
        session=db,
        project_id=project.id,
        title=data.title,
        text=data.text,
        author=current_user,
        parent_slug=data.parent_slug,
        comments=data.comments,
    )
    # Reload author for response
    content = await _service.get_page_version(db, page.id, content.version)
    return _page_with_content(page, content)


@router.get("/projects/{project_key}/wiki-link-targets/")
async def wiki_link_targets(
    project_key: str,
    q: str = Query("", max_length=256),
    limit: int = Query(10, ge=1, le=20),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[WikiLinkSuggestion]:
    """Suggest live local or cross-project wiki link targets for the editor."""
    return await suggest_wiki_links(db, current_user, project_key, q, limit)


@router.get(
    "/projects/{project_key}/wiki/graph/",
    response_model=WikiGraphResponse,
)
async def get_wiki_graph(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> WikiGraphResponse:
    """Get the link graph for the project wiki."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_view_wiki(current_user, project.id, db)

    wiki = await _service.get_wiki(db, project.id)
    if wiki is None:
        return WikiGraphResponse(nodes=[], edges=[])
    graph = await _link_service.get_wiki_graph(db, wiki.id, current_user)

    return WikiGraphResponse(
        nodes=[WikiGraphNode(**n) for n in graph["nodes"]],
        edges=[WikiGraphEdge(**e) for e in graph["edges"]],
    )


@router.get(
    "/projects/{project_key}/wiki/trash/",
    response_model=WikiTrashListResponse,
)
async def list_deleted_wiki_pages(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiTrashListResponse:
    """List soft-deleted wiki pages (trash).

    Needs ``view_wiki`` as well as ``delete_wiki_pages``: the trash shows page
    titles. An agent's person needs both too: ``view_wiki`` is a read
    permission, and ``delete_wiki_pages`` gates this read
    (``agent_read_guard``: 403, audited).
    """
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_view_wiki(current_user, project.id, db)
    await _require_delete_wiki(current_user, project.id, db)
    await agent_read_guard.require(db, current_user, Permission.DELETE_WIKI_PAGES, project.id)

    pages = await _service.list_deleted_pages(db, project.id)
    from specivo.schemas.wiki import WikiDeletedPageOut

    return WikiTrashListResponse(
        items=[
            WikiDeletedPageOut(
                id=p.id,
                title=p.title,
                slug=p.slug,
                parent_id=p.parent_id,
                protected=p.protected,
                lock_version=p.lock_version,
                created_at=p.created_at,
                updated_at=p.updated_at,
                deleted_at=p.deleted_at,
                deleted_by_id=p.deleted_by_id,
            )
            for p in pages
        ]
    )


@router.post(
    "/projects/{project_key}/wiki/{slug}/restore/",
    response_model=WikiPageOut,
)
async def restore_wiki_page(
    project_key: str,
    slug: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiPageOut:
    """Restore a soft-deleted wiki page: ``view_wiki`` and ``delete_wiki_pages``, as for the trash it comes from."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_view_wiki(current_user, project.id, db)
    await _require_delete_wiki(current_user, project.id, db)
    # The person first: a refusal must not tell a slug in the trash from a missing one.
    await agent_write_guard.wiki_page_restore(db, current_user, project.id)

    page = await _service.find_deleted_page(db, project.id, slug)

    await _service.restore_page(db, page.id, project_id=project.id, actor=current_user)
    await db.refresh(page)
    return _page_out(page)


@router.get(
    "/projects/{project_key}/wiki/{slug}/",
    response_model=WikiPageWithContent,
)
async def get_wiki_page(
    project_key: str,
    slug: str,
    request: Request,
    current_user: User = Depends(get_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> WikiPageWithContent:
    """Get a wiki page by slug (follows redirects).

    Reading one page is the whole of the wiki an anonymous visitor may reach:
    not the page list, the version history, a single old version, the trash or
    the link graph. Each of those is a separate route and none of them uses
    ``get_reader``.
    """
    anonymous = current_user.is_anonymous
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)

    if anonymous:
        # One refusal for every reason. A project with the wiki module
        # switched off and one opted in to issues alone both answer with the
        # same 401 the missing and private projects produced above, rather
        # than the 403 the signed-in path uses.
        if not await check_module_permission(db, current_user, project.id, Permission.VIEW_WIKI):
            raise AnonymousAccessDeniedError()
    else:
        await _require_wiki_module(project.id, db)
        await _require_view_wiki(current_user, project.id, db)

    try:
        page, content = await _service.get_page(db, project.id, slug)
    except NotFoundError:
        if anonymous:
            raise AnonymousAccessDeniedError() from None
        raise

    # Audit log the resource view. Skipped for anonymous visitors so that a
    # crawler walking the wiki cannot fill security_audit_logs with one row
    # per page it reads.
    if not anonymous:
        try:
            from specivo.services.security_audit_service import SecurityAuditService

            _audit_service = SecurityAuditService()
            await _audit_service.log_resource_viewed(
                session=db,
                user_id=current_user.id,
                resource="wiki_page",
                resource_key=page.slug,
                resource_id=page.id,
                project_id=project.id,
                request=request,
            )
        except Exception:
            import logging

            logging.getLogger(__name__).warning("Failed to log wiki view audit", exc_info=True)

    return _page_with_content(page, content)


@router.patch(
    "/projects/{project_key}/wiki/{slug}/",
    response_model=WikiPageWithContent,
)
async def update_wiki_page(
    project_key: str,
    slug: str,
    data: WikiPageUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiPageWithContent:
    """Update wiki page content, title, and/or parent."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_manage_wiki(current_user, project.id, db)

    # Resolve the page first
    page, _old_content = await _service.get_page(db, project.id, slug)

    # Rename if title changed
    if data.title and data.title != page.title:
        page = await _service.rename_page(db, page.id, data.title, data.lock_version, current_user)
        # lock_version was bumped by rename — refresh for update_page
        data.lock_version = page.lock_version

    # Update parent if changed
    if data.parent_slug is not None:
        new_parent = (await _service.get_page(db, project.id, data.parent_slug))[0] if data.parent_slug else None
        if (new_parent.id if new_parent is not None else None) != page.parent_id:
            await _service.set_parent(db, page, new_parent, current_user)
            await db.refresh(page)
            data.lock_version = page.lock_version

    page, content = await _service.update_page(
        session=db,
        page_id=page.id,
        text=data.text,
        author=current_user,
        lock_version=data.lock_version,
        comment=data.comments,
    )
    # Reload content with author
    content = await _service.get_page_version(db, page.id, content.version)
    return _page_with_content(page, content)


@router.delete(
    "/projects/{project_key}/wiki/{slug}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_wiki_page(
    project_key: str,
    slug: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Soft-delete a wiki page."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_delete_wiki(current_user, project.id, db)

    page, _ = await _service.get_page(db, project.id, slug)
    await _service.delete_page(db, page.id, deleted_by=current_user)


@router.post(
    "/projects/{project_key}/wiki/{slug}/rename/",
    response_model=WikiPageWithContent,
)
async def rename_wiki_page(
    project_key: str,
    slug: str,
    data: WikiPageRename,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiPageWithContent:
    """Rename a wiki page (creates a redirect from the old slug)."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_manage_wiki(current_user, project.id, db)

    page, _ = await _service.get_page(db, project.id, slug)
    page = await _service.rename_page(db, page.id, data.title, data.lock_version, current_user)

    # Get latest content for the response
    _, content = await _service.get_page(db, project.id, page.slug)
    return _page_with_content(page, content)


@router.get(
    "/projects/{project_key}/wiki/{slug}/versions/",
    response_model=WikiVersionsResponse,
)
async def get_wiki_page_history(
    project_key: str,
    slug: str,
    include_text: bool = Query(
        False,
        description="Include each version's full text. Off by default: a long page with many versions"
        " would send all of them; read one version from /versions/{version_num}/ instead.",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiVersionsResponse:
    """Get version history for a wiki page (without the versions' text unless ``include_text``)."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_view_wiki(current_user, project.id, db)

    page, _ = await _service.get_page(db, project.id, slug)
    versions = await _service.get_page_history(db, page.id, with_text=include_text)

    return WikiVersionsResponse(
        versions=[
            WikiVersionListItem(
                version=v.version,
                author=IdName(id=v.author_id, name=v.author.display_name),
                comments=v.comments,
                created_at=v.created_at,
                text=v.text if include_text else None,
            )
            for v in versions
        ]
    )


@router.get(
    "/projects/{project_key}/wiki/{slug}/versions/{version_num}/",
    response_model=WikiContentVersionOut,
)
async def get_wiki_page_version(
    project_key: str,
    slug: str,
    version_num: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WikiContentVersionOut:
    """Get a specific content version of a wiki page."""
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    await _require_wiki_module(project.id, db)
    await _require_view_wiki(current_user, project.id, db)

    page, _ = await _service.get_page(db, project.id, slug)
    content = await _service.get_page_version(db, page.id, version_num)

    return WikiContentVersionOut(
        version=content.version,
        author=IdName(id=content.author_id, name=content.author.display_name),
        comments=content.comments,
        created_at=content.created_at,
        text=content.text,
    )
