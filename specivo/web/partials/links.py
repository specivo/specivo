"""htmx partials for the link graph: "Mentioned in" on an issue, "Linked from" on a wiki page,
and "Possibly related" (suggested links, with Accept and Dismiss) on both.

Both are lazy-loaded the first time they are opened, so the page itself runs
no link queries. They read the same permission-filtered graph as the REST API
and the MCP tool (``EntityLinkService.get_links``): a text, comment or page the
reader may not see is left out, never shown with its title hidden.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import ENTITY_LINKS_MAX_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_service import EntityLinkService, resolve_root
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, wiki_ref
from specivo.web.deps import get_current_user_optional, get_templates, login_redirect

#: The roots these partials serve: an issue's or a page's links and suggestions (a decision has neither panel).
_ITEM_ROOTS = (ISSUE, WIKI_PAGE)


async def _item_root(db: AsyncSession, user: User, ref: str) -> tuple[str, Any] | None:
    """The issue or page *ref* names if *user* may see it; None for anything else (the panel's 404)."""
    try:
        root = await resolve_root(db, user, ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        return None
    return root if root[0] in _ITEM_ROOTS else None


if TYPE_CHECKING:
    from specivo.models.user import User

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)
_service = EntityLinkService()


def group_backlinks(graph: LinkGraph) -> dict[str, list[dict[str, Any]]]:
    """Sort the incoming text links of *graph* into wiki pages, issues and comments, one row per source."""
    from specivo.services.link_provenance import describe_label

    nodes = {n.ref: n for n in graph.nodes}
    groups: dict[str, list[dict[str, Any]]] = {"wiki_pages": [], "issues": [], "comments": []}
    seen: set[tuple[str, str]] = set()
    for edge in graph.edges:
        if edge.direction != "in" or edge.source not in nodes:
            continue
        node = nodes[edge.source]
        group = "comments" if edge.via else ("wiki_pages" if node.type == "wiki_page" else "issues")
        key = (group, edge.via or node.ref)
        if key in seen:
            continue
        seen.add(key)
        groups[group].append(
            {
                "ref": node.ref.removeprefix("wiki:"),
                "title": node.title,
                "url": edge.via_url or node.url,
                "project": node.project,
                "status": node.status,
                "label": edge.label,
                "via": edge.via,
                "origin": describe_label(edge.provenance),
            }
        )
    return groups


def concept_rows(graph: LinkGraph, *, can_review: bool, can_review_rules: bool = False) -> list[dict[str, Any]]:
    """The concepts the root mentions, with the provenance label, and Confirm and Reject where they apply.

    A glossary rule's mention is reviewed only with *can_review_rules* (``manage_glossary`` as well).
    """
    from specivo.models.provenance import ORIGIN_RULE
    from specivo.services.link_provenance import describe_label
    from specivo.services.provenance import CONFIRMATION_CONFIRMED, CONFIRMATION_EXPLICIT

    nodes = {n.ref: n for n in graph.nodes}
    rows = []
    for edge in graph.edges:
        node = nodes.get(edge.target)
        if node is None or edge.id is None:
            continue
        state = (edge.provenance or {}).get("confirmation", CONFIRMATION_EXPLICIT)
        reviewable = can_review_rules if (edge.provenance or {}).get("origin") == ORIGIN_RULE else can_review
        rows.append(
            {
                "edge": edge.id,
                "name": node.title,
                "kind": node.status,
                "confidence": edge.label,
                "passage": edge.passage,
                "origin": describe_label(edge.provenance),
                "confirmation": state,
                "can_confirm": reviewable and state not in (CONFIRMATION_EXPLICIT, CONFIRMATION_CONFIRMED),
                "can_reject": reviewable and state != CONFIRMATION_EXPLICIT,
            }
        )
    return rows


async def render_links_block(
    request: Request, db: AsyncSession, user: User, ref: str, *, error: str | None = None, done: str | None = None
) -> Response:
    """The Links block of the issue or page *ref*: text backlinks, typed links (with Add and Remove), concepts."""
    from specivo.core.i18n import gettext as _
    from specivo.models.provenance import ORIGIN_RULE
    from specivo.services.entity_link_concepts import KIND_MENTIONS
    from specivo.services.entity_link_kinds import TEXT_LINK_KINDS
    from specivo.services.entity_link_reader import GraphReader  # the reader the three reads share
    from specivo.services.link_review import mention_review_rights
    from specivo.services.typed_link_service import ItemProjects
    from specivo.web.partials.typed_links import typed_rows

    root = await _item_root(db, user, ref)
    if root is None:
        return HTMLResponse("<p>Not found</p>", status_code=404)

    # One reader and one project cache for the whole block, so the root is described, and its
    # project read, once (the block's cost must not grow with its sections or its rows).
    reader = GraphReader(db, user)
    projects = ItemProjects(db)
    # Typed links have a section of their own (both ways, with Remove), so only text links are grouped here.
    graph = await _service.get_links(
        db, user, root, direction="in", kinds=TEXT_LINK_KINDS, limit=ENTITY_LINKS_MAX_LIMIT, reader=reader
    )
    groups = group_backlinks(graph)
    mentions = await _service.get_links(
        db, user, root, direction="out", kinds=[KIND_MENTIONS], limit=ENTITY_LINKS_MAX_LIMIT, reader=reader
    )
    project_id = await projects.project_id(root)
    can_review, can_review_rules = False, False
    if project_id is not None and mentions.edges:
        rules = any((edge.provenance or {}).get("origin") == ORIGIN_RULE for edge in mentions.edges)
        can_review, can_review_rules = await mention_review_rights(db, user, root, project_id=project_id, rules=rules)
    concepts = concept_rows(mentions, can_review=can_review, can_review_rules=can_review_rules)
    if root[0] == "issue":
        empty_text = _("No wiki page, issue or comment mentions this issue yet.")
    else:
        empty_text = _("No wiki page, issue or comment links here yet.")
    return get_templates().TemplateResponse(
        request,
        "pages/_backlinks.html",
        context={
            "root_ref": graph.root.ref if graph.root else ref,
            "groups": groups,
            "concepts": concepts,
            "total": sum(len(rows) for rows in groups.values()),
            "truncated": graph.truncated or mentions.truncated,
            "empty_text": empty_text,
            "error": error,
            "done": done,
            **await typed_rows(db, user, root, reader=reader, projects=projects),
        },
    )


async def _signed_in_render(request: Request, db: AsyncSession, ref: str) -> Response:
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    return await render_links_block(request, db, cast("User", user_obj), ref)


@router.get("/issues/{issue_ref}/mentions/", response_class=HTMLResponse)
async def issue_mentions_partial(issue_ref: str, request: Request, db: AsyncSession = DB_SESSION) -> Response:
    """The "Mentioned in" section of an issue's Relations tab: texts that link to the issue, and its concepts."""
    return await _signed_in_render(request, db, issue_ref)


@router.get("/projects/{project_key}/wiki/{slug}/backlinks/", response_class=HTMLResponse)
async def wiki_backlinks_partial(
    project_key: str, slug: str, request: Request, db: AsyncSession = DB_SESSION
) -> Response:
    """The "Linked from" block of a wiki page: texts that link to the page, and its concepts."""
    return await _signed_in_render(request, db, wiki_ref(project_key, slug))


@router.post("/links/review/", response_class=HTMLResponse)
async def review_link_partial(request: Request, db: AsyncSession = DB_SESSION) -> Response:
    """Confirm or reject one concept mention from the Links block, then show the block again.

    The form names the item the block belongs to (``ref``), the edge
    (``edge``, e.g. ``mention:31``) and ``op`` (the button pressed). A
    refusal is shown above the block rather than as an error page.
    """
    from specivo.core.i18n import gettext as _
    from specivo.services.link_review import OP_CONFIRM, REVIEW_OPS

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    form = await request.form()
    ref = str(form.get("ref") or "")[:300]
    edge = str(form.get("edge") or "")[:40]
    op = str(form.get("op") or "")
    if op not in REVIEW_OPS or not ref or not edge:
        return HTMLResponse("<p>Bad request</p>", status_code=400)
    error = await _try_review(db, user, op, edge)
    if error is not None:
        return await render_links_block(request, db, user, ref, error=error)
    done = _("Confirmed.") if op == OP_CONFIRM else _("Rejected. It will not be suggested again.")
    return await render_links_block(request, db, user, ref, done=done)


async def _try_review(db: AsyncSession, user: User, op: str, edge: str) -> str | None:
    """Review *edge* in a savepoint; the message to show when it is refused, else None."""
    from specivo.core.exceptions import AppError
    from specivo.core.i18n import gettext as _
    from specivo.services.link_review import review
    from specivo.services.provenance import CODE_NOT_CONFIRMABLE

    savepoint = await db.begin_nested()
    try:
        await review(db, user, op, edge)
    except AppError as exc:
        if savepoint.is_active:
            await savepoint.rollback()
        if isinstance(exc, NotFoundError):
            return _("That link is no longer available.")
        if isinstance(exc, PermissionDeniedError) or exc.status_code == 403:
            return _("You do not have permission to confirm or reject this link.")
        if exc.code == CODE_NOT_CONFIRMABLE:
            return _("This link needs no confirmation.")
        return exc.message
    await savepoint.commit()
    return None


# ---------------------------------------------------------------------------
# Possibly related: suggested links, with Accept and Dismiss
# ---------------------------------------------------------------------------


async def _render_suggestions(
    request: Request, db: AsyncSession, user: User, ref: str, *, error: str | None = None, done: str | None = None
) -> Response:
    """The "Possibly related" list: issues and wiki pages apart, at most ``SIMILAR_LINKS_WEB_LIMIT_PER_TYPE``
    of each, best score first, each with a plain-text preview of its content."""
    from specivo.core.constants import SIMILAR_LINKS_PREVIEW_CHARS, SIMILAR_LINKS_WEB_LIMIT_PER_TYPE
    from specivo.services.entity_link_kinds import KIND_SIMILAR
    from specivo.services.link_suggestion_previews import item_previews

    root = await _item_root(db, user, ref)
    if root is None:
        return HTMLResponse("<p>Not found</p>", status_code=404)
    graph = await _service.get_links(
        db, user, root, direction="both", kinds=[KIND_SIMILAR], limit=ENTITY_LINKS_MAX_LIMIT
    )
    nodes = {n.ref: n for n in graph.nodes}
    from specivo.services.link_suggestion_decisions import decide_permissions

    allowed = await decide_permissions(db, user, root)
    found: dict[str, list[tuple[float, Any, str | None]]] = {"issue": [], "wiki_page": []}
    for edge in graph.edges:
        node = nodes.get(edge.target)
        if not edge.suggested or node is None or node.type not in found:
            continue
        found[node.type].append((float(edge.label or 0), node, edge.method))
    groups: dict[str, list[dict[str, Any]]] = {}
    hidden: dict[str, int] = {}
    for node_type, scored in found.items():
        scored.sort(key=lambda pair: -pair[0])
        groups[node_type] = [
            {
                "ref": node.ref,
                "key": graph.keys.get(node.ref),
                "shown_ref": node.ref.removeprefix("wiki:"),
                "title": node.title,
                "url": node.url,
                "status": node.status,
                "score": f"{score:.3f}",
                "method": method,
                # Two issues are linked by a relation; anything else by a typed link.
                "both_issues": root[0] == "issue" and node.type == "issue",
                "can_decide": allowed.get(node.type, False),
            }
            for score, node, method in scored[:SIMILAR_LINKS_WEB_LIMIT_PER_TYPE]
        ]
        hidden[node_type] = max(0, len(scored) - SIMILAR_LINKS_WEB_LIMIT_PER_TYPE)
    shown = [row for rows in groups.values() for row in rows]
    keys = [(str(row["key"][0]), int(row["key"][1])) for row in shown if row["key"]]
    previews = await item_previews(db, keys, SIMILAR_LINKS_PREVIEW_CHARS)
    for row in shown:
        key = row.pop("key")
        row["preview"] = previews.get((str(key[0]), int(key[1])), "") if key else ""
    return get_templates().TemplateResponse(
        request,
        "pages/_link_suggestions.html",
        context={
            "root_ref": graph.root.ref if graph.root else ref,
            "groups": groups,
            "hidden": hidden,
            "total": len(shown),
            "error": error,
            "done": done,
        },
    )


@router.get("/issues/{issue_ref}/suggestions/", response_class=HTMLResponse)
async def issue_suggestions_partial(issue_ref: str, request: Request, db: AsyncSession = DB_SESSION) -> Response:
    """The "Possibly related" section of an issue's Relations tab: suggested links, with Accept and Dismiss."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    return await _render_suggestions(request, db, cast("User", user_obj), issue_ref)


@router.get("/projects/{project_key}/wiki/{slug}/suggestions/", response_class=HTMLResponse)
async def wiki_suggestions_partial(
    project_key: str, slug: str, request: Request, db: AsyncSession = DB_SESSION
) -> Response:
    """The "Possibly related" block of a wiki page: suggested links, with Accept and Dismiss."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    return await _render_suggestions(request, db, cast("User", user_obj), wiki_ref(project_key, slug))


@router.post("/link-suggestions/", response_class=HTMLResponse)
async def decide_suggestion_partial(request: Request, db: AsyncSession = DB_SESSION) -> Response:
    """Accept or dismiss one suggestion from the "Possibly related" list, then show the list again.

    The form names the item the list belongs to (``ref``), the other end
    (``other_ref``), ``op`` (the button pressed) and, to accept, ``link_type``.
    A refusal is shown above the list rather than as an error page. From the
    Context panel the form also sends ``view=context`` and its ``budget``, and
    the panel comes back instead, the accepted item now a linked row.
    """
    from specivo.core.exceptions import AppError
    from specivo.core.i18n import gettext as _
    from specivo.services.link_suggestion_decisions import OP_ACCEPT, OPS, decide

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    form = await request.form()
    ref = str(form.get("ref") or "")[:300]
    other_ref = str(form.get("other_ref") or "")[:300]
    op = str(form.get("op") or "")
    link_type = str(form.get("link_type") or "") or None
    if op not in OPS or not ref or not other_ref:
        return HTMLResponse("<p>Bad request</p>", status_code=400)
    try:
        source = await resolve_root(db, user, ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        return HTMLResponse("<p>Not found</p>", status_code=404)
    # A savepoint, so a refusal half-way leaves nothing behind when the page answers normally.
    savepoint = await db.begin_nested()
    try:
        target = await resolve_root(db, user, other_ref)
        decision = await decide(db, user, op, source, target, link_type=link_type if op == OP_ACCEPT else None)
        await savepoint.commit()
    except (AppError, ValueError) as exc:
        if savepoint.is_active:
            await savepoint.rollback()
        return await _shown_after(request, db, user, form, error=_refusal(exc))
    done = _("Linked.") if decision.op == OP_ACCEPT else _("Dismissed. It will not be suggested again.")
    return await _shown_after(request, db, user, form, done=done)


async def _shown_after(
    request: Request, db: AsyncSession, user: User, form: Any, *, error: str | None = None, done: str | None = None
) -> Response:
    """The block the decision was made in, shown again: "Possibly related", or the Context panel (``view=context``)."""
    from specivo.web.partials.context import VIEW_CONTEXT, clamped_budget, render_panel

    ref = str(form.get("ref") or "")[:300]
    if str(form.get("view") or "") == VIEW_CONTEXT:
        # The decision is saved: a hand-edited budget must not turn the answer into an error.
        budget = clamped_budget(str(form.get("budget") or "")[:20])
        response = await render_panel(request, db, user, ref, budget=budget, focus="suggested", error=error, done=done)
        refresh = "sp-refresh-suggestions"
    else:
        response = await _render_suggestions(request, db, user, ref, error=error, done=done)
        refresh = "sp-refresh-context"
    if done:
        response.headers["HX-Trigger-After-Swap"] = refresh
    return response


def _refusal(exc: Exception) -> str:
    from specivo.core.exceptions import AppError
    from specivo.core.i18n import gettext as _

    if isinstance(exc, NotFoundError | ValueError):
        return _("That suggestion is no longer available.")
    if isinstance(exc, PermissionDeniedError):
        return _("You do not have permission to link these items.")
    return exc.message if isinstance(exc, AppError) else str(exc)
