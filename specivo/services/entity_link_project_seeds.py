"""The seeds of a project graph: the issues and wiki pages of a project with the most links a reader may see.

``EntityLinkService.get_project_graph`` starts from at most
``ENTITY_LINKS_MAX_EXPANDED`` seeds. An item scores one for each text link,
relation and parent/child link (as the read's kinds ask) between it and
another item of the project that the reader may see: what the reader may not
see (a private issue, another project, a comment) never decides which items
are picked, so the choice of seeds reveals nothing hidden.

The count reads only the project's own links. The text links are found
through their source, one index probe per item type (the issues of the
project, then its live pages), into one ``UNION ALL`` read once; a link has
one source, so the branches never overlap. Each end that is an item of the
project the reader may see then counts. Before, every view joined the whole
``entity_links`` table with an ``OR`` over both sources and both targets,
four times, whatever the size of the project.

Nothing is cached: the degrees depend on the reader's visibility and on every
link, relation and parent change, and a cache keyed by all of that would cost
more to keep exact than the read costs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import false, func, or_, select, true, union_all

from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.relation import IssueRelation
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.entity_link_kinds import KIND_CHILD, KIND_PARENT, KIND_RELATION, KIND_SIMILAR, STORED_LINK_KINDS
from specivo.services.entity_link_source import wiki_created_at
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.core.time_window import TimeWindow
    from specivo.services.entity_link_model import NodeKey
    from specivo.services.entity_link_reader import GraphReader

#: The kinds the ranking counts; any other kind asked for fills free seed places with recent items.
_RANKED_KINDS = STORED_LINK_KINDS | {KIND_RELATION, KIND_PARENT, KIND_CHILD, KIND_SIMILAR}


async def project_seeds(
    session: AsyncSession,
    reader: GraphReader,
    project_id: int,
    wanted: frozenset[str],
    count: int,
    window: TimeWindow,
) -> list[NodeKey]:
    """The *count* most linked issues and live wiki pages of the project that the reader may see.

    Only links between two items of the project that the reader may see
    are counted. The seeds come back sorted by type and id, not by their
    score. With a *window*, only edges dated inside it
    count, and only items that existed at its ``as_of``.
    """
    issue_ids, page_ids = await _visible_items(session, reader, project_id, window)
    issue_parts, page_parts = _scored_ends(issue_ids, page_ids, wanted, window)
    if wanted & {KIND_PARENT, KIND_CHILD}:
        issue_parts.extend(await _hierarchy_scores(session, reader, Issue, issue_ids, window))
        page_parts.extend(await _hierarchy_scores(session, reader, WikiPage, page_ids, window))
    ranked: list[tuple[int, NodeKey]] = []
    for node_type, parts in ((ISSUE, issue_parts), (WIKI_PAGE, page_parts)):
        if not parts:
            continue
        union = parts[0].union_all(*parts[1:]).subquery()
        rows = await session.execute(
            select(union.c.id, func.count().label("score"))
            .group_by(union.c.id)
            .order_by(func.count().desc(), union.c.id)
            .limit(count)
        )
        ranked.extend((score, (node_type, item_id)) for item_id, score in rows)
    ranked.sort(key=lambda pair: (-pair[0], pair[1][0], pair[1][1]))
    nodes = [node for _score, node in ranked][:count]
    if len(nodes) < count and wanted - _RANKED_KINDS:
        await _fill_with_recent(session, nodes, count, issue_ids, page_ids)
    # The reader's own checks still decide (the same ones as every edge's ends).
    await reader.load(nodes)
    return sorted(node for node in nodes if reader.visible(node))


async def _visible_items(
    session: AsyncSession, reader: GraphReader, project_id: int, window: TimeWindow
) -> tuple[Any, Any]:
    """The project's issues and live pages the reader may see (as of the window), as two id subqueries."""
    from specivo.services.issue_module_clause import module_visible_issues_clause

    visible = await module_visible_issues_clause(session, reader.user)
    issue_query = select(Issue.id).where(Issue.project_id == project_id, window.created_clause(Issue.created_at))
    if visible is not None:
        issue_query = issue_query.where(visible)
    page_query = (
        select(WikiPage.id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(
            Wiki.project_id == project_id,
            WikiPage.deleted_at.is_(None),
            window.created_clause(wiki_created_at()),
        )
    )
    if not await reader.hubs.wiki_readable(project_id):
        page_query = page_query.where(false())
    return issue_query.scalar_subquery(), page_query.scalar_subquery()


def _scored_ends(
    issue_ids: Any, page_ids: Any, wanted: frozenset[str], window: TimeWindow
) -> tuple[list[Any], list[Any]]:
    """One ``SELECT id`` per counted end of a link, for issues and for pages: each row scores one for its item."""
    issue_parts: list[Any] = []
    page_parts: list[Any] = []
    text_kinds = wanted & STORED_LINK_KINDS
    if text_kinds:
        links = _text_links(issue_ids, page_ids, text_kinds, window)
        for column, parts in (
            (links.c.source_issue_id, issue_parts),
            (links.c.target_issue_id, issue_parts),
            (links.c.source_wiki_page_id, page_parts),
            (links.c.target_wiki_page_id, page_parts),
        ):
            parts.append(select(column.label("id")).where(column.is_not(None)))
    if KIND_RELATION in wanted:
        both_issues = (
            IssueRelation.issue_from_id.in_(issue_ids),
            IssueRelation.issue_to_id.in_(issue_ids),
            window.clause(IssueRelation.created_at),
        )
        for column in (IssueRelation.issue_from_id, IssueRelation.issue_to_id):
            issue_parts.append(select(column.label("id")).where(*both_issues))  # noqa: PERF401
    return issue_parts, page_parts


async def _hierarchy_scores(
    session: AsyncSession, reader: GraphReader, model: Any, ids: Any, window: TimeWindow
) -> list[Any]:
    from specivo.services.entity_link_time import issue_parent_date

    in_window: ColumnElement[bool] = true()
    if window.active:
        date = await issue_parent_date(session, reader.user) if model is Issue else wiki_created_at()
        in_window = window.clause(date)
    conditions = (model.id.in_(ids), model.parent_id.in_(ids), in_window)
    return [select(column.label("id")).where(*conditions) for column in (model.parent_id, model.id)]


def _text_links(issue_ids: Any, page_ids: Any, kinds: frozenset[str], window: TimeWindow) -> Any:
    """The text links between two visible items of the project, as a CTE of their two ends (read once).

    Found through their source (an issue's or a page's own text; links in
    comments never counted), one index probe per item type.
    """
    columns = (
        EntityLink.source_issue_id,
        EntityLink.source_wiki_page_id,
        EntityLink.target_issue_id,
        EntityLink.target_wiki_page_id,
    )
    common = (EntityLink.kind.in_(kinds), window.clause(EntityLink.created_at))
    from_project = union_all(
        select(*columns).where(EntityLink.source_issue_id.in_(issue_ids), *common),
        select(*columns).where(EntityLink.source_wiki_page_id.in_(page_ids), *common),
    ).subquery()
    return (
        select(from_project)
        .where(or_(from_project.c.target_issue_id.in_(issue_ids), from_project.c.target_wiki_page_id.in_(page_ids)))
        .cte("project_links")
    )


async def _fill_with_recent(
    session: AsyncSession, nodes: list[NodeKey], count: int, issue_ids: Any, page_ids: Any
) -> None:
    """Fill the free seed places with the most recently updated issues, then the newest pages."""
    room = count - len(nodes)
    taken = set(nodes)
    recent_issues = await session.execute(
        select(Issue.id).where(Issue.id.in_(issue_ids)).order_by(Issue.updated_at.desc(), Issue.id.desc()).limit(room)
    )
    recent_pages = await session.execute(
        select(WikiPage.id).where(WikiPage.id.in_(page_ids)).order_by(WikiPage.id.desc()).limit(room)
    )
    recent: list[NodeKey] = [(ISSUE, i) for i in recent_issues.scalars()]
    recent += [(WIKI_PAGE, p) for p in recent_pages.scalars()]
    for node in recent:
        if len(nodes) >= count:
            break
        if node not in taken:
            nodes.append(node)
            taken.add(node)
