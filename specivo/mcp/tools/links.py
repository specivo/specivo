"""MCP tools: the link graph between issues, wiki pages, attachments and structured nodes (tags, versions, ...)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.time_window import SINCE, TimeWindow, parse_time_bound, parse_window
from specivo.mcp.tools._common import _link_svc, _log_tool
from specivo.mcp.untrusted import content_block, name_in_line, one_line, one_line_strings
from specivo.models.user import User
from specivo.services.audit_link_project import shared_project
from specivo.services.entity_link_refs import canonical_ref
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from specivo.schemas.passage_link import ConversationQuoteOut


def _short_title(title: str | None) -> str:
    """*title* on one line, cut at ``INLINE_TITLE_MAX`` characters (the full one is in ``specivo_get_links``)."""
    from specivo.core.constants import INLINE_TITLE_MAX

    text = one_line(title)
    return text if len(text) <= INLINE_TITLE_MAX else text[: INLINE_TITLE_MAX - 1].rstrip() + "…"


def _link_item(node: Any) -> str:
    text = f"{one_line(node.ref)} {_short_title(node.title)}".strip()
    if node.status:
        text += f" [{one_line(node.status)}]"
    return text


def _capped(label: str, items: list[str]) -> list[str]:
    """``Label: a; b; ...`` capped at ``ENTITY_LINKS_INLINE_LIMIT`` items, or nothing when empty.

    A longer list ends with ``+N more: specivo_get_links``, which lists them all.
    """
    from specivo.core.constants import ENTITY_LINKS_INLINE_LIMIT

    if not items:
        return []
    shown = items[:ENTITY_LINKS_INLINE_LIMIT]
    line = f"{label}: " + "; ".join(shown)
    if len(items) > len(shown):
        line += f"; +{len(items) - len(shown)} more: specivo_get_links"
    return [line]


async def _link_lines(
    session: AsyncSession, user: User, root: tuple[str, int], *, suggestions: bool = True
) -> list[str]:
    """``Links to:``, ``Linked from:``, ``Related:``, ``Broken links:``, ``Decisions:``, ``Conversations:`` (with
    their quotes in a content block) and ``Possibly related:``.

    Text links, typed links and relations only (parent, children, commits and
    pull requests have lines of their own), filtered for *user* like
    ``specivo_get_links``. Tags, versions, sprints, metadata values and the
    assignee are never listed here: the issue and page output already shows
    them, and a hub would only repeat itself on every item. Each list holds
    at most ``ENTITY_LINKS_INLINE_LIMIT`` items, titles cut at
    ``INLINE_TITLE_MAX`` characters. ``Possibly related:`` lists at most
    ``SIMILAR_LINKS_INLINE_LIMIT`` suggested links (similar content, not
    linked), without their scores (``specivo_get_links(include_suggestions=true)``
    has them), and only when *suggestions* is true.
    """
    from specivo.core.constants import ENTITY_LINKS_MAX_LIMIT
    from specivo.services.entity_link_kinds import KIND_RELATION, STORED_LINK_KINDS

    graph = await _link_svc.get_links(
        session,
        user,
        root,
        direction="both",
        kinds=STORED_LINK_KINDS | {KIND_RELATION} | _DECISION_LINE_KINDS,
        limit=ENTITY_LINKS_MAX_LIMIT,
    )
    lists = _neighbour_lists(graph)
    lines = [line for label, items in lists.items() for line in _capped(label, items)]
    lines += _decision_lines(graph)
    lines += await conversation_lines(session, user, root)
    if suggestions:
        lines += await _suggestion_lines(session, user, root)
    return lines


def _neighbour_lists(graph: Any) -> dict[str, list[str]]:
    """The items of the ``Links to``, ``Linked from``, ``Related`` and ``Broken links`` lines, in that order."""
    nodes = {n.ref: n for n in graph.nodes}
    lists: dict[str, list[str]] = {"Links to": [], "Linked from": [], "Related": [], "Broken links": []}
    seen: set[tuple[str, str]] = set()
    for edge in (e for e in graph.edges if e.kind not in _DECISION_LINE_KINDS):
        placed = _neighbour_item(edge, nodes, seen)
        if placed is not None and placed[1] not in lists[placed[0]]:
            lists[placed[0]].append(placed[1])
    return lists


def _neighbour_item(edge: Any, nodes: dict[str, Any], seen: set[tuple[str, str]]) -> tuple[str, str] | None:
    """Which line *edge* goes on and its item there; ``None`` for an end not shown or a pair already listed."""
    from specivo.services.entity_link_kinds import KIND_RELATION

    if edge.broken:
        return "Broken links", one_line(edge.target)
    if edge.kind == KIND_RELATION:
        node = nodes.get(edge.target)
        return (
            None if node is None else ("Related", f"{one_line(edge.relation_type)} {_link_item(node)}{_marker(edge)}")
        )
    other = edge.target if edge.direction == "out" else edge.source
    if (edge.direction or "", other) in seen or other not in nodes:
        return None
    seen.add((edge.direction or "", other))
    return ("Links to" if edge.direction == "out" else "Linked from"), _text_link_item(edge, nodes[other])


def _text_link_item(edge: Any, node: Any) -> str:
    """A text or typed link's item: the other end, the link type, the comment it is written in, its marker."""
    from specivo.models.entity_link import KIND_TYPED_LINK

    item = _link_item(node)
    if edge.kind == KIND_TYPED_LINK and edge.label:
        item += f" ({one_line(edge.label)})"
    if edge.via and edge.direction == "in":
        item += f" (comment {one_line(edge.via)})"
    return item + _marker(edge)


#: Quotes the ``Conversations:`` line of an issue or page shows at most (each cut like the graph's quotes).
CONVERSATION_QUOTES_SHOWN = 5


async def conversation_lines(session: AsyncSession, user: User, root: tuple[str, int]) -> list[str]:
    """``Conversations:`` the meetings and chats whose excerpts are linked to the item, then their quotes.

    Only conversations the caller (and the person an agent acts for) may open
    (``conversation_quotes.quotes_for_item``): no line, count or hint of any other.
    At most :data:`CONVERSATION_QUOTES_SHOWN` quotes in a content block, newest first,
    each with its passages, speaker and time, parts in time order; then a
    ``Span dropped:`` line for quotes an edit widened to whole passages.
    """
    from specivo.mcp.tools.meeting_common import local, zone_of
    from specivo.services.context_pack_passages import passage_excerpt
    from specivo.services.conversation_quotes import quotes_for_item
    from specivo.services.entity_link_meetings import GRAPH_QUOTE_MAX_CHARS

    quotes, total = await quotes_for_item(
        session, root, user, limit=CONVERSATION_QUOTES_SHOWN, max_chars=GRAPH_QUOTE_MAX_CHARS
    )
    if not quotes:
        return []
    zone = zone_of(user.timezone)
    named: dict[str, str] = {}
    for quote in quotes:
        named.setdefault(quote.ref, f"{one_line(quote.ref)} {name_in_line(quote.title)} {local(quote.at, zone)}")
    line = "Conversations: " + "; ".join(named.values())
    if total > len(quotes):
        line += f"; {total - len(quotes)} more quotes"
    body = [f"{quote.anchor} {passage_excerpt(quote)}" for quote in quotes]
    return [line, *content_block(body, "conversation quotes"), *_span_dropped_line(quotes)]


def _span_dropped_line(quotes: list[ConversationQuoteOut]) -> list[str]:
    """``Span dropped:`` the quotes whose linked words changed in a transcript edit, so they show whole passages.

    Outside the content block: it is the server's note, not words of the conversation.
    """
    dropped = [one_line(quote.anchor) for quote in quotes if quote.span_dropped_at is not None]
    if not dropped:
        return []
    return [
        "Span dropped: "
        + ", ".join(dropped)
        + " (the quoted words changed in a transcript edit; showing the whole passage)"
    ]


#: The decision edges an item's output lists on its ``Decisions:`` line.
_DECISION_LINE_KINDS = frozenset({"decision_link", "decided_in"})


def _decision_lines(graph: Any) -> list[str]:
    """``Decisions:`` the decisions tied to the item that the reader may see, each with how it is tied.

    Linked to it (``implemented_by``, ``documented_in``, ``relates``), decided
    on it (``decided here``) or in one of its comments (``decided in ACME-12#3``),
    as ``specivo_get_links`` shows them: a decision, a source or a comment the
    reader may not see is left out.
    """
    from specivo.services.entity_link_decisions import KIND_DECIDED_IN
    from specivo.services.entity_link_types import DECISION

    nodes = {n.ref: n for n in graph.nodes if n.type == DECISION}
    ties: dict[str, list[str]] = {}
    for edge in graph.edges:
        if edge.kind not in _DECISION_LINE_KINDS or edge.source not in nodes:
            continue
        if edge.kind == KIND_DECIDED_IN:
            tie = f"decided in {one_line(edge.via)}" if edge.via else "decided here"
        else:
            tie = one_line(edge.label)
        ties.setdefault(edge.source, []).append(tie)
    items = [f"{_link_item(nodes[ref])} ({', '.join(how)})" for ref, how in ties.items()]
    return _capped("Decisions", items)


def _marker(edge: Any) -> str:
    """`` {similarity confirmed}`` after a link nobody made on purpose; nothing after an explicit one."""
    from specivo.services.link_provenance import note

    marker = note(one_line_strings(edge.provenance), one_line(edge.label) or None, agents=False)
    return f" {marker}" if marker else ""


async def _suggestion_lines(session: AsyncSession, user: User, root: tuple[str, int]) -> list[str]:
    """``Possibly related (suggested, not linked):`` with the best few suggested links the reader may see."""
    from specivo.core.constants import SIMILAR_LINKS_INLINE_LIMIT
    from specivo.services.entity_link_kinds import KIND_SIMILAR

    graph = await _link_svc.get_links(
        session, user, root, direction="both", kinds=[KIND_SIMILAR], limit=SIMILAR_LINKS_INLINE_LIMIT
    )
    nodes = {n.ref: n for n in graph.nodes}
    items = [
        f"{_link_item(nodes[edge.target])} ({'keyword' if edge.method == 'keyword' else 'semantic'})"
        for edge in graph.edges
        if edge.suggested and edge.target in nodes
    ]
    if not items:
        return []
    return ["Possibly related (suggested, not linked): " + "; ".join(items[:SIMILAR_LINKS_INLINE_LIMIT])]


GET_LINKS_FORMATS = ("json", "compact")


def _one_line_in_place[G](graph: G) -> G:
    """*graph* (a link graph or a path) with every ref, title and status on one line, for the compact lines.

    Refs too: the ref of a tag or a metadata value holds the name people gave it.
    """
    for node in [getattr(graph, "root", None), getattr(graph, "to", None), *(getattr(graph, "nodes", None) or [])]:
        if node is not None:
            node.ref = one_line(node.ref)
            node.title = one_line(node.title)
            node.status = one_line(node.status) or None
    for edge in getattr(graph, "edges", None) or []:
        edge.source, edge.target = one_line(edge.source), one_line(edge.target)
        edge.label = one_line(edge.label) or None
        edge.via = one_line(edge.via) or None
        edge.provenance = one_line_strings(edge.provenance)
    return graph


def _agent_json(data: dict[str, Any]) -> str:
    """A link graph or path as JSON for an agent: names on one line, no mention passages, no quotes.

    A passage is a piece of the prose that mentions a concept, a quote the words
    of a meeting; JSON answers carry names and refs only, so both stay out (the
    web page shows them; an edge citing a meeting keeps its ``anchor`` and
    ``excerpt``, and the compact format adds the quotes in a content block).
    """
    path = data.get("path")
    for edge in [*data.get("edges", []), *((path or {}).get("edges", []))]:
        edge.pop("passage", None)
        edge.pop("quote", None)
    return json.dumps(one_line_strings(data), ensure_ascii=False, indent=1)


def quote_block(edges: Any) -> list[str]:
    """The quotes of the edges citing a meeting, one line each (``anchor (passages): words``), in a content block."""
    lines = [
        f"{one_line(edge.anchor)} ({one_line(edge.excerpt)}{'; from a file' if edge.imported else ''}): "
        f"{one_line(edge.quote)}"
        for edge in edges or []
        if edge.quote and edge.anchor
    ]
    return content_block(lines, "conversation quotes")


def _compact(text: str, edges: Any) -> str:
    return "\n".join([text, *quote_block(edges)])


def _checked_read(
    user: User, format: str, filter: dict[str, Any] | None, bounds: tuple[str | None, str | None, str | None]
) -> tuple[dict[str, Any], TimeWindow]:
    """The parsed filter and time window of a ``specivo_get_links`` call, after checking the format."""
    from specivo.services.entity_link_query import parse_filter

    if format not in GET_LINKS_FORMATS:
        raise ValueError(f"format must be one of: {', '.join(GET_LINKS_FORMATS)}")
    flt = parse_filter(filter)
    window = parse_window(*bounds, tz=user.timezone)
    if flt and window.as_of is not None:
        # The filter matches today's values; the nodes would show those of then.
        raise ValidationError("filter cannot be combined with as_of", field="filter")
    return flt, window


async def _root_project_id(session: AsyncSession, root: tuple[str, Any]) -> int | None:
    """The project of an issue or wiki page root, so its row names the project (and a hidden wiki is left out)."""
    from sqlalchemy import select

    from specivo.models.issue import Issue
    from specivo.models.wiki import Wiki, WikiPage

    kind, node_id = root
    if kind == "issue":
        return await session.scalar(select(Issue.project_id).where(Issue.id == node_id))
    if kind == "wiki_page":
        return await session.scalar(
            select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == node_id)
        )
    return None


async def _get_links(  # noqa: PLR0913 - one parameter per tool argument
    session: AsyncSession,
    user: User,
    ref: str,
    direction: str = "both",
    depth: int = 1,
    types: list[str] | None = None,
    limit: int = 50,
    to: str | None = None,
    filter: dict[str, Any] | None = None,
    format: str = "json",
    include_suggestions: bool = False,
    since: str | None = None,
    until: str | None = None,
    as_of: str | None = None,
) -> str:

    from specivo.core.constants import ENTITY_LINKS_MAX_LIMIT
    from specivo.services.entity_link_compact import compact_graph, compact_path
    from specivo.services.entity_link_concepts import KIND_MENTIONS, NODE_CONCEPT
    from specivo.services.entity_link_kinds import with_suggestions
    from specivo.services.entity_link_query import apply_filter, cap_nodes, find_path
    from specivo.services.entity_link_service import AGENT_DEFAULT_KINDS, resolve_root

    flt, window = _checked_read(user, format, filter, (since, until, as_of))
    root = await resolve_root(session, user, ref, hubs=True)
    event = AuditEvent.WIKI_READ if root[0] == "wiki_page" else AuditEvent.ISSUE_READ
    if to is not None:
        if flt:
            raise ValueError("filter cannot be combined with to=; a path is the shortest one, whatever it passes")
        goal = await resolve_root(session, user, to, hubs=True)
        path_types = [KIND_MENTIONS if t == NODE_CONCEPT else t for t in types] if types else types
        path = await find_path(session, user, root, goal, types=path_types, window=window)
        await _log_tool(
            session,
            user,
            event,
            "get_links",
            {"ref": canonical_ref(ref), "to": canonical_ref(to)},
            # A path names both ends: filed under a project only when both are in it (``audit_link_project``).
            project_id=shared_project(await _root_project_id(session, root), await _root_project_id(session, goal)),
        )
        if format == "compact":
            return _compact(compact_path(_one_line_in_place(path)), path.edges)
        return _agent_json(path.as_dict())
    # ``concept`` names the node type; its edges are ``mentions``.
    named = [KIND_MENTIONS if t == NODE_CONCEPT else t for t in types] if types else None
    kinds, defaults = with_suggestions(named, AGENT_DEFAULT_KINDS, include_suggestions)
    graph = await _link_svc.get_links(
        session,
        user,
        root,
        direction=direction,
        depth=depth,
        kinds=kinds,
        # A filter drops nodes after the read: read as many as allowed, then cut to the limit.
        limit=ENTITY_LINKS_MAX_LIMIT if flt else limit,
        default_kinds=defaults,
        count_attachments=True,
        suggestions=include_suggestions,
        window=window,
    )
    if flt:
        cap_nodes(await apply_filter(session, user, graph, flt), limit)
    await _log_tool(
        session,
        user,
        event,
        "get_links",
        {"ref": canonical_ref(ref), "direction": direction},
        project_id=await _root_project_id(session, root),
    )
    if format == "compact":
        return _compact(compact_graph(_one_line_in_place(graph)), graph.edges)
    return _agent_json(graph.as_dict())


async def _link_suggestion(
    session: AsyncSession,
    user: User,
    op: str,
    ref: str,
    other_ref: str,
    link_type: str | None = None,
) -> str:
    """Accept or dismiss the suggested link between *ref* and *other_ref*, both of which *user* must see."""
    from specivo.core.exceptions import ValidationError
    from specivo.services.entity_link_service import resolve_root
    from specivo.services.link_suggestion_decisions import OP_ACCEPT, OPS, decide

    if op not in OPS:
        raise ValidationError(f"op must be one of: {', '.join(OPS)}", field="op")
    source = await resolve_root(session, user, ref)
    target = await resolve_root(session, user, other_ref)
    decision = await decide(session, user, op, source, target, link_type=link_type)
    event = AuditEvent.LINK_SUGGESTION_ACCEPTED if op == OP_ACCEPT else AuditEvent.LINK_SUGGESTION_DISMISSED
    details = {"op": op, "ref": decision.source_ref, "other_ref": decision.target_ref}
    if decision.link_type:
        details["link_type"] = decision.link_type
    await _log_tool(session, user, event, "link_suggestion", details, project_id=decision.audit_project_id)
    return one_line(decision.describe())


async def _resolve_refs(session: AsyncSession, user: User, refs: list[str], since: str | None = None) -> str:
    """JSON: per ref, whether *user* may open it now, its page, when it changed and whether after *since*."""

    from specivo.services.ref_resolution import resolve_refs

    when = parse_time_bound(since, field=SINCE, tz=user.timezone)
    answers = await resolve_refs(session, user, refs, when)
    await _log_tool(session, user, AuditEvent.REFS_RESOLVED, "resolve_refs", {"count": len(refs)})
    items = []
    for answer in answers:
        item: dict[str, Any] = {"ref": answer.ref, "visible": answer.visible}
        for name in ("current", "url", "changed", "error"):
            if getattr(answer, name) is not None:
                item[name] = getattr(answer, name)
        if answer.updated_at is not None:
            item["updated_at"] = answer.updated_at.isoformat()
        items.append(item)
    out: dict[str, Any] = {"refs": items}
    if when is not None:
        out["since"] = when.isoformat()
    return json.dumps(one_line_strings(out), ensure_ascii=False, indent=1)


#: The ops of ``specivo_link``.
LINK_OPS = ("add", "remove", "confirm", "reject")


async def _link_end(session: AsyncSession, user: User, ref: str | None, name: str) -> tuple[str, int]:
    """The issue or page *ref* names if *user* may see it; else an error that never names it."""
    from specivo.core.exceptions import NotFoundError, PermissionDeniedError
    from specivo.services.entity_link_service import resolve_root
    from specivo.services.typed_link_service import not_found

    if not ref:
        raise ValidationError(f"{name} is required", field=name)
    try:
        return await resolve_root(session, user, ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        raise not_found() from None


async def _link(
    session: AsyncSession,
    user: User,
    op: str,
    ref: str | None = None,
    other_ref: str | None = None,
    link_type: str | None = None,
    edge: str | None = None,
) -> str:
    """Add, remove, confirm or reject a typed link (``specivo_link``); one line saying what happened."""
    if op == "add":
        return await _link_add(session, user, ref, other_ref, link_type)
    if op == "remove":
        return await _link_remove(session, user, ref, other_ref, edge)
    if op in ("confirm", "reject"):
        return await _link_review(session, user, op, edge)
    raise ValidationError(f"op must be one of: {', '.join(LINK_OPS)}", field="op")


async def _link_add(
    session: AsyncSession, user: User, ref: str | None, other_ref: str | None, link_type: str | None
) -> str:
    from specivo.services.typed_link_service import LinkExistsError, add_typed_link, audit_details

    if not link_type:
        from specivo.models.entity_link import TYPED_LINK_TYPES

        raise ValidationError(f"link_type is required: one of {', '.join(TYPED_LINK_TYPES)}", field="link_type")
    source = await _link_end(session, user, ref, "ref")
    target = await _link_end(session, user, other_ref, "other_ref")
    savepoint = await session.begin_nested()
    try:
        added = await add_typed_link(session, user, source, target, link_type)
    except LinkExistsError as exc:
        await savepoint.rollback()
        return f"Already linked as {exc.link_type} (link:{exc.link_id}); nothing changed."
    await savepoint.commit()
    await _log_tool(
        session, user, AuditEvent.TYPED_LINK_ADDED, "link", audit_details(added), project_id=added.audit_project_id
    )
    return one_line(f"Linked: {added.source_ref} {added.link_type} {added.target_ref} ({added.edge})")


async def _link_remove(
    session: AsyncSession, user: User, ref: str | None, other_ref: str | None, edge: str | None
) -> str:
    from specivo.core.exceptions import NotFoundError
    from specivo.services.typed_link_service import audit_details, find_between, parse_link_id, remove_typed_link

    if edge:
        link_id = parse_link_id(edge)
        if link_id is None:
            raise NotFoundError("Link not found: edge is a typed link id such as link:12")
    else:
        source = await _link_end(session, user, ref, "ref")
        target = await _link_end(session, user, other_ref, "other_ref")
        link = await find_between(session, source, target)
        if link is None:
            return "No typed link between these items; nothing removed."
        link_id = link.id
    removed = await remove_typed_link(session, user, link_id)
    await _log_tool(
        session,
        user,
        AuditEvent.TYPED_LINK_REMOVED,
        "link",
        audit_details(removed),
        project_id=removed.audit_project_id,
    )
    return one_line(f"Removed: {removed.source_ref} {removed.link_type} {removed.target_ref} ({removed.edge})")


async def _link_review(session: AsyncSession, user: User, op: str, edge: str | None) -> str:
    from specivo.services.link_review import review

    if not edge:
        raise ValidationError(
            "edge is required: the id of an edge from specivo_get_links, e.g. mention:31", field="edge"
        )
    done = await review(session, user, op, edge)
    if not done.changed:
        return f"{done.edge} was already {'confirmed' if op == 'confirm' else 'rejected'}; nothing changed."
    return f"{'Confirmed' if op == 'confirm' else 'Rejected'} {done.edge}."
