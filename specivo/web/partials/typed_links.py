"""htmx partials for typed links in the Links block: the list with Remove, the "Add link" form and its targets.

The Links block of an issue ("Mentioned in") and of a wiki page ("Linked
from") is rendered by ``specivo.web.partials.links``; this module gives it the
typed links of the item, both ways (:func:`typed_rows`), and handles the two
forms it holds: adding a typed link and removing one. Both post here, and the
block is shown again with a message, as the concept Confirm / Reject buttons
do. The target field suggests issues the reader may see and wiki pages of the
item's project (:func:`link_targets`); a ref typed by hand works too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.models.entity_link import KIND_TYPED_LINK, TYPED_LINK_TYPES
from specivo.services.entity_link_model import LinkGraph, NodeKey
from specivo.web.deps import get_current_user_optional, login_redirect

if TYPE_CHECKING:
    from specivo.models.user import User
    from specivo.services.entity_link_reader import GraphReader
    from specivo.services.typed_link_service import ItemProjects

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)

#: Wiki pages suggested in the target field, before the issues.
_PAGE_SUGGESTIONS = 5


def type_choices() -> list[dict[str, str]]:
    """The link types of the form's select, each with a one-line explanation (read "this item <type> target")."""
    from specivo.core.i18n import gettext as _

    explained = {
        "documents": _("documents: describes the target, e.g. a spec page for an issue"),
        "implements": _("implements: builds what the target specifies"),
        "decided_in": _("decided in: the decision about this was made in the target"),
        "supersedes": _("supersedes: replaces the target"),
        "see_also": _("see also: related reading"),
    }
    return [{"value": value, "label": explained[value]} for value in TYPED_LINK_TYPES]


async def typed_rows(
    db: AsyncSession,
    user: User,
    root: NodeKey,
    *,
    reader: GraphReader | None = None,
    projects: ItemProjects | None = None,
) -> dict[str, Any]:
    """The typed links of *root* both ways, each with whether *user* may remove it, and whether they may add one.

    *reader* and *projects* are shared with the other sections of the Links
    block. The sources' projects are read in one batch, so Remove costs no
    query per row.
    """
    from specivo.core.constants import ENTITY_LINKS_MAX_LIMIT
    from specivo.services.entity_link_service import EntityLinkService
    from specivo.services.link_provenance import describe_label
    from specivo.services.typed_link_service import ItemProjects

    graph = await EntityLinkService().get_links(
        db, user, root, direction="both", kinds=[KIND_TYPED_LINK], limit=ENTITY_LINKS_MAX_LIMIT, reader=reader
    )
    nodes = {n.ref: n for n in graph.nodes}
    may = projects if projects is not None else ItemProjects(db)
    editable = await may.linkable_sources(user, _sources(graph, root))
    rows = []
    for edge in graph.edges:
        outgoing = edge.direction == "out"
        node = nodes.get(edge.target if outgoing else edge.source)
        if node is None or edge.id is None:
            continue
        source_key = root if outgoing else graph.keys.get(node.ref)
        rows.append(
            {
                "edge": edge.id,
                "outgoing": outgoing,
                "link_type": edge.label or "",
                "ref": node.ref.removeprefix("wiki:"),
                "title": node.title,
                "url": node.url,
                "status": node.status,
                "origin": describe_label(edge.provenance),
                "can_remove": source_key in editable,
            }
        )
    return {
        "typed": rows,
        "typed_truncated": graph.truncated,
        "can_add_link": root in editable,
        "link_types": type_choices(),
        "targets_url": f"/partials/links/targets/?ref={_root_ref(graph, root)}",
    }


def _sources(graph: LinkGraph, root: NodeKey) -> list[NodeKey]:
    """The items Remove is judged on: the root, and the item each incoming link comes from."""
    return [root, *(key for edge in graph.edges if (key := graph.keys.get(edge.source)) is not None)]


def _root_ref(graph: LinkGraph, root: NodeKey) -> str:
    from urllib.parse import quote

    return quote(graph.root.ref if graph.root else f"{root[0]}:{root[1]}", safe="")


@router.get("/links/targets/", response_model=None)
async def link_targets(
    request: Request,
    db: AsyncSession = DB_SESSION,
    ref: str = Query(..., max_length=300),
    q: str = Query("", max_length=100),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
    pages_only: bool = Query(False),
) -> Response:
    """Targets for the "Add link" field of *ref*'s Links block: ``[{key, subject}]``, the key being the ref.

    Wiki pages of the item's project whose title or slug matches come first
    (on the first page only), then issues the reader may see, by key or
    subject. The item itself is left out.
    """
    from specivo.services.entity_link_service import resolve_root
    from specivo.services.issue_service import IssueService

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return JSONResponse([], status_code=401)
    user = cast("User", user_obj)
    try:
        root = await resolve_root(db, user, ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        return JSONResponse([], status_code=404)
    pages = await _matching_pages(db, user, root, q.strip())
    if pages_only:
        return JSONResponse(pages[offset : offset + limit])
    issue_offset = max(0, offset - len(pages))
    rows: list[dict[str, Any]] = [] if offset else list(pages)[:limit]
    if len(q.strip()) >= 2 and limit > len(rows):
        found = await IssueService().autocomplete(
            db, q, user, limit=limit - len(rows), offset=issue_offset, module_gate=True
        )
        rows += [{"key": row["key"], "subject": row["subject"]} for row in found if row["key"] != ref.strip()]
    return JSONResponse(rows)


async def _matching_pages(db: AsyncSession, user: User, root: NodeKey, q: str) -> list[dict[str, Any]]:
    """Up to ``_PAGE_SUGGESTIONS`` pages of *root*'s project matching *q* that *user* may see, *root* excluded."""
    from specivo.models.project import Project
    from specivo.models.wiki import Wiki, WikiPage
    from specivo.services.entity_link_reader import GraphReader
    from specivo.services.entity_link_types import wiki_ref
    from specivo.services.link_suggestion_service import item_info

    project_id, _ref = await item_info(db, (str(root[0]), int(root[1])))
    stmt = (
        select(WikiPage.id, WikiPage.title, WikiPage.slug, Project.key)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .join(Project, Project.id == Wiki.project_id)
        .where(Wiki.project_id == project_id, WikiPage.deleted_at.is_(None))
        .order_by(func.lower(WikiPage.title))
        .limit(_PAGE_SUGGESTIONS + 1)
    )
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(
            or_(WikiPage.title.ilike(f"%{escaped}%", escape="\\"), WikiPage.slug.ilike(f"%{escaped}%", escape="\\"))
        )
    found = [row for row in (await db.execute(stmt)).all() if ("wiki_page", row.id) != tuple(root)]
    reader = GraphReader(db, user)
    await reader.load([("wiki_page", row.id) for row in found])
    return [
        {"key": wiki_ref(row.key, row.slug), "subject": row.title}
        for row in found
        if reader.visible(("wiki_page", row.id))
    ][:_PAGE_SUGGESTIONS]


@router.post("/links/typed/", response_class=HTMLResponse)
async def typed_link_partial(request: Request, db: AsyncSession = DB_SESSION) -> Response:
    """Add (``op=add``: ``other_ref``, ``link_type``) or remove (``op=remove``: ``edge``) a typed link of ``ref``.

    The Links block of ``ref`` is shown again, with what happened or why it was refused above it.
    """
    from specivo.web.partials.links import render_links_block

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    form = await request.form()
    ref = str(form.get("ref") or "")[:300]
    op = str(form.get("op") or "")
    if op not in ("add", "remove") or not ref:
        return HTMLResponse("<p>Bad request</p>", status_code=400)
    savepoint = await db.begin_nested()
    try:
        if op == "add":
            done = await _add(request, db, user, ref, form)
        else:
            done = await _remove(request, db, user, form)
    except (AppError, ValueError) as exc:
        if savepoint.is_active:
            await savepoint.rollback()
        return await render_links_block(request, db, user, ref, error=_refusal(exc))
    await savepoint.commit()
    return await render_links_block(request, db, user, ref, done=done)


async def _add(request: Request, db: AsyncSession, user: User, ref: str, form: Any) -> str:
    from specivo.core.i18n import gettext as _
    from specivo.services.entity_link_service import resolve_root
    from specivo.services.security_audit_service import AuditEvent
    from specivo.services.typed_link_service import add_typed_link, audit, not_found

    other_ref = str(form.get("other_ref") or "").strip()[:300]
    link_type = str(form.get("link_type") or "")[:20]
    if not other_ref:
        raise AppError(code="validation_error", message=_("Choose the item to link to."), status_code=422)
    try:
        source = await resolve_root(db, user, ref)
        target = await resolve_root(db, user, other_ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        raise not_found() from None
    added = await add_typed_link(db, user, source, target, link_type)
    await audit(db, user, AuditEvent.TYPED_LINK_ADDED, added, "web", request)
    return _("Linked.")


async def _remove(request: Request, db: AsyncSession, user: User, form: Any) -> str:
    from specivo.core.i18n import gettext as _
    from specivo.services.security_audit_service import AuditEvent
    from specivo.services.typed_link_service import audit, parse_link_id, remove_typed_link

    link_id = parse_link_id(str(form.get("edge") or "")[:40])
    if link_id is None:
        raise NotFoundError("Link not found")
    removed = await remove_typed_link(db, user, link_id)
    await audit(db, user, AuditEvent.TYPED_LINK_REMOVED, removed, "web", request)
    return _("Link removed.")


def _refusal(exc: Exception) -> str:
    from specivo.core.i18n import gettext as _
    from specivo.services.typed_link_service import CODE_LINK_EXISTS

    if isinstance(exc, NotFoundError | ValueError):
        return _("That item or link is not available.")
    if isinstance(exc, PermissionDeniedError) or (isinstance(exc, AppError) and exc.status_code == 403):
        return _("You do not have permission to link from this item.")
    if isinstance(exc, AppError) and exc.code == CODE_LINK_EXISTS:
        return _("These items are already linked.")
    return exc.message if isinstance(exc, AppError) else str(exc)
