"""Link graph API: what an issue, wiki page or hub links to, what links to it, and a project's graph."""

from __future__ import annotations

from typing import NamedTuple

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.time_window import TIME_WINDOW
from specivo.core.constants import ENTITY_LINKS_DEFAULT_LIMIT, ENTITY_LINKS_MAX_LIMIT
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.security import get_current_user
from specivo.core.time_window import TimeWindow
from specivo.models.user import User
from specivo.schemas.links import (
    LinkGraphOut,
    LinkProvenanceOut,
    LinkReviewIn,
    LinkReviewOut,
    TypedLinkIn,
    TypedLinkOut,
)
from specivo.services.entity_link_kinds import with_suggestions
from specivo.services.entity_link_model import NodeKey
from specivo.services.entity_link_nodes import HubReader
from specivo.services.entity_link_service import (
    ALL_KINDS,
    ITEM_KINDS,
    EntityLinkService,
    resolve_root,
)
from specivo.services.entity_link_types import wiki_ref
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["links"])
_service = EntityLinkService()

_DIRECTION = Query(
    "both",
    pattern="^(in|out|both)$",
    description="in (backlinks, relations towards it, parent and children), out, or both",
)
_DEPTH = Query(1, ge=1, le=2, description="1, or 2 to expand issue and wiki-page neighbours once more")
_EXPAND_CHATS = Query(
    True,
    description=(
        "With depth=2 and kinds naming a kind of the chats (discussed_in, requested_in, with_client, wrote_in): "
        "also read the chats met on the way. false keeps each a leaf, with its client when with_client is read; "
        "a chat as the root still lists its links"
    ),
)


class _Hops(NamedTuple):
    """How far a read goes from its root."""

    depth: int
    expand_chats: bool


def _hops(depth: int = _DEPTH, expand_chats: bool = _EXPAND_CHATS) -> _Hops:
    return _Hops(depth, expand_chats)


_HOPS = Depends(_hops)
_KINDS = Query(
    None,
    description=(
        "Comma-separated edge kinds to keep: "
        + ", ".join(sorted(ALL_KINDS))
        + ". When omitted, every kind except the structured-node ones (tagged, in_component, in_metadata, "
        "targets_version, in_sprint, assigned_to, mentions, and the people edges authored, commented, edited, "
        "logged_time, spoke_in and wrote_in that a project switches on in graph_people_edges, and the client "
        "ones with_client and client_of), which add tag, component, metadata, version, sprint, user, concept "
        "and client nodes with their degree, and except similar (suggested links), which "
        "comes only when named or with include_suggestions=true"
    ),
)
_INCLUDE_SUGGESTIONS = Query(
    False,
    description=(
        "Add suggested links (kind similar, suggested: true, the cosine score in label) to the kinds read: "
        "issues and wiki pages with similar content that are not linked yet. With kind mentions read, also "
        "keep the concept mentions below the project's confidence threshold (suggested: true)"
    ),
)
_LIMIT = Query(ENTITY_LINKS_DEFAULT_LIMIT, ge=1, le=ENTITY_LINKS_MAX_LIMIT, description="Neighbour nodes at most")


def _parse_kinds(kinds: str | None) -> list[str] | None:
    if not kinds:
        return None
    parsed = [k.strip() for k in kinds.split(",") if k.strip()]
    unknown = sorted(set(parsed) - ALL_KINDS)
    if unknown:
        raise ValidationError(f"Unknown link kind(s): {', '.join(unknown)}", field="kinds")
    return parsed


async def _graph(
    db: AsyncSession,
    user: User,
    root: NodeKey,
    direction: str,
    hops: _Hops,
    kinds: str | None,
    limit: int,
    include_suggestions: bool,
    window: TimeWindow,
) -> LinkGraphOut:
    parsed, defaults = with_suggestions(_parse_kinds(kinds), ITEM_KINDS, include_suggestions)
    graph = await _service.get_links(
        db,
        user,
        root,
        direction=direction,
        depth=hops.depth,
        kinds=parsed,
        limit=limit,
        default_kinds=defaults,
        suggestions=include_suggestions,
        window=window,
        expand_chats=hops.expand_chats,
    )
    return LinkGraphOut.model_validate(graph.as_dict())


@router.get("/issues/{issue_ref}/links/", response_model=LinkGraphOut)
async def get_issue_links(
    issue_ref: str,
    direction: str = _DIRECTION,
    hops: _Hops = _HOPS,
    kinds: str | None = _KINDS,
    limit: int = _LIMIT,
    include_suggestions: bool = _INCLUDE_SUGGESTIONS,
    window: TimeWindow = TIME_WINDOW,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> LinkGraphOut:
    """Links of an issue: what it links to (text links, relations, parent, children, attachments,
    commits, pull requests) and what links to it (backlinks from issues, comments and wiki pages).

    Only what the caller may see is returned; a link to or from a hidden item is left out entirely.
    Every edge has ``at``. ``since`` / ``until`` keep the edges made in that period (the root always
    stays); ``as_of`` shows what existed then (``as_of_semantics``), with issue statuses of that time.
    422 for ``since`` after ``until``, or ``as_of`` with either.
    """
    root = await resolve_root(db, current_user, issue_ref)
    return await _graph(db, current_user, root, direction, hops, kinds, limit, include_suggestions, window)


@router.get("/projects/{project_key}/wiki/{slug}/links/", response_model=LinkGraphOut)
async def get_wiki_page_links(
    project_key: str,
    slug: str,
    direction: str = _DIRECTION,
    hops: _Hops = _HOPS,
    kinds: str | None = _KINDS,
    limit: int = _LIMIT,
    include_suggestions: bool = _INCLUDE_SUGGESTIONS,
    window: TimeWindow = TIME_WINDOW,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> LinkGraphOut:
    """Links of a wiki page: what it links to and what links to it (backlinks), filtered for the caller.

    ``since``, ``until`` and ``as_of`` as on the issue route.
    """
    root = await resolve_root(db, current_user, wiki_ref(project_key, slug))
    return await _graph(db, current_user, root, direction, hops, kinds, limit, include_suggestions, window)


@router.get("/links/", response_model=LinkGraphOut)
async def get_links(
    ref: str = Query(
        ...,
        min_length=1,
        max_length=600,
        description=(
            "The root: ACME-12, wiki:ACME/slug, decision:ACME/<number>, tag:ACME/<name>, component:ACME/<value>, "
            "metadata:ACME/<key>/<value>, version:ACME/<name>, sprint:ACME/<name>, user:<login>, "
            "meeting:ACME/<number>, chat:ACME/<number> or client:<key>"
        ),
    ),
    direction: str = _DIRECTION,
    hops: _Hops = _HOPS,
    kinds: str | None = _KINDS,
    limit: int = _LIMIT,
    include_suggestions: bool = _INCLUDE_SUGGESTIONS,
    window: TimeWindow = TIME_WINDOW,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> LinkGraphOut:
    """Links of any node the link graph can start from: an issue, a wiki page, or a tag, component, metadata
    value, version, sprint, user or client (whose members are listed). The graph view uses it to expand a hub node.

    A root the caller may not see is not found, as on the issue and wiki page routes.
    """
    try:
        root = await resolve_root(db, current_user, ref, hubs=True)
    except ValueError as exc:
        raise ValidationError(str(exc), field="ref") from None
    return await _graph(db, current_user, root, direction, hops, kinds, limit, include_suggestions, window)


@router.get("/projects/{project_key}/links/", response_model=LinkGraphOut)
async def get_project_links(
    project_key: str,
    kinds: str | None = _KINDS,
    limit: int = _LIMIT,
    include_suggestions: bool = _INCLUDE_SUGGESTIONS,
    window: TimeWindow = TIME_WINDOW,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> LinkGraphOut:
    """The project's link graph: its most linked issues and wiki pages with their links, filtered for the caller.

    With ``since`` / ``until`` / ``as_of`` the items are ranked by the links inside the window, and only the
    edges inside it are shown. ``root`` is null and edges have no direction. A project the caller cannot
    reach, or whose issues and wiki they may not read, is not found.
    """
    try:
        project = await ProjectService().get_readable_by_key(db, project_key.upper(), current_user)
    except NotFoundError:
        raise NotFoundError("Project not found") from None
    hubs = HubReader(db, current_user)
    if not (await hubs.issues_readable(project.id) or await hubs.wiki_readable(project.id)):
        raise NotFoundError("Project not found")
    parsed, defaults = with_suggestions(_parse_kinds(kinds), ITEM_KINDS, include_suggestions)
    graph = await _service.get_project_graph(
        db, current_user, project.id, kinds=parsed, limit=limit, default_kinds=defaults, window=window
    )
    return LinkGraphOut.model_validate(graph.as_dict())


async def _review(db: AsyncSession, user: User, op: str, data: LinkReviewIn) -> LinkReviewOut:
    from specivo.services.link_provenance import shape_for
    from specivo.services.link_review import review

    done = await review(db, user, op, data.edge)
    shape = await shape_for(db, user, done.row)
    return LinkReviewOut(
        op=op, edge=done.edge, changed=done.changed, provenance=LinkProvenanceOut.model_validate(shape)
    )


@router.post("/links/confirm/", response_model=LinkReviewOut)
async def confirm_link(
    data: LinkReviewIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> LinkReviewOut:
    """Confirm a link a rule or a model made (``edge`` from a link graph read, e.g. ``mention:31``).

    Needs what making the link needs, in every project it touches: ``manage_issue_relations`` for a
    relation, ``edit_issues`` or ``manage_wiki`` on the source (and on a target in another project) for a
    stored link or a concept mention. 404 when the edge does not exist
    or you may not see both ends (the same answer for both); 422 ``not_confirmable`` for a link made on
    purpose or written in a text. Through an API key every project it touches must allow it (``ai_agent_confirm``, else
    403 ``agent_confirm_not_allowed``) and the state is ``agent_confirmed``; a person signed in gets
    ``confirmed``. Confirming again changes nothing.
    """
    return await _review(db, current_user, "confirm", data)


@router.post("/links/reject/", response_model=LinkReviewOut)
async def reject_link(
    data: LinkReviewIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> LinkReviewOut:
    """Reject a concept mention a model or a rule made: it leaves the graph, and the next extraction run does not
    bring it back. The same permission, 404 and API key rules as confirming; 422 ``not_confirmable`` for any
    other link.
    """
    return await _review(db, current_user, "reject", data)


# -- typed links made by hand -------------------------------------------------------


async def _typed_end(db: AsyncSession, user: User, ref: str) -> NodeKey:
    """The issue or page *ref* names, if *user* may see it; 404 that never names it otherwise."""
    from specivo.services.typed_link_service import not_found

    try:
        return await resolve_root(db, user, ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        raise not_found() from None


@router.post("/links/", response_model=TypedLinkOut, status_code=status.HTTP_201_CREATED)
async def add_typed_link(
    data: TypedLinkIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TypedLinkOut:
    """Add a typed link from an issue or wiki page (``source``) to another (``target``), without a suggestion.

    ``link_type``: ``documents``, ``implements``, ``decided_in``, ``supersedes`` or ``see_also`` (any other
    value is 422 with the allowed values). Two issues are 422: they are linked by a relation
    (``POST /api/v1/issues/{key}/relations/``). Needs ``edit_issues`` on an issue source or ``manage_wiki``
    on a page source (403); an end you may not see is 404, the same as a missing one, and is not named.
    A pair already linked either way is 422 ``link_exists`` (``details.edge`` names the link). The link
    shows from both ends (kind ``typed_link``) with provenance ``person`` or ``agent``.
    """
    from specivo.services.link_provenance import shape_for
    from specivo.services.security_audit_service import AuditEvent
    from specivo.services.typed_link_service import audit

    source = await _typed_end(db, current_user, data.source)
    target = await _typed_end(db, current_user, data.target)
    added = await _service.add_typed_link(db, current_user, source, target, data.link_type)
    await audit(db, current_user, AuditEvent.TYPED_LINK_ADDED, added, "api", request)
    shape = await shape_for(db, current_user, added.link)
    return TypedLinkOut(
        id=added.edge,
        source=added.source_ref,
        target=added.target_ref,
        link_type=added.link_type,
        provenance=LinkProvenanceOut.model_validate(shape),
    )


@router.delete("/links/{link_id}/", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def remove_typed_link(
    link_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Remove a typed link (``link:12`` or ``12``, the ``id`` of the edge in a link graph read).

    From either end: the permission is that of adding it (``edit_issues`` or ``manage_wiki`` on its source,
    403). A link that does not exist, is no typed link, or has an end you may not see is 404. A suggestion
    the link was accepted from stays accepted, so the pair is not suggested again.
    """
    from specivo.services.security_audit_service import AuditEvent
    from specivo.services.typed_link_service import audit, parse_link_id

    row_id = parse_link_id(link_id)
    if row_id is None:
        raise NotFoundError("Link not found")
    removed = await _service.remove_typed_link(db, current_user, row_id)
    await audit(db, current_user, AuditEvent.TYPED_LINK_REMOVED, removed, "api", request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
