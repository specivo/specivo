"""When each edge of the link graph came into being, and the time filters of a read (``since``, ``until``, ``as_of``).

Edge time (``LinkEdge.at``)
---------------------------
Every edge gets the time it came into being, read from its own row where it
has one:

- stored links (``entity_links``), relations, concept mentions, tags,
  attachments, commits and pull requests linked by a repository, suggested
  links: their ``created_at``. A stored link keeps its row while the text
  still holds it, so editing a description elsewhere does not move it. A
  link added by a live edit is dated by that edit; the text rows a full
  rebuild (after a restored dump too) or an import creates take the source's date;
- the version, sprint and assignee of an issue, and an issue's parent: the
  newest field change in the issue's history that set the current value
  (``journal_details``), else the issue's ``created_at``. Parent changes are
  recorded by imports only, so a parent edge is mostly dated by the child's
  creation; a parent change away from an issue the reader may not see is
  skipped, as the issue history skips it;
- a component or other metadata value, and a commit SHA typed into the
  ``commits`` metadata: the newest metadata change that added the value,
  else the issue's ``created_at``;
- a wiki page's parent: the child page's ``created_at`` (pages keep no
  history of their parent);
- the decision edges carry their time from their own read
  (``entity_link_decisions``).

Only changes recorded in history entries that are not private are read.
Each family is read in one batched query for all the edges of a hop, never
one per edge.

The filters (:class:`EdgeClock`)
-------------------------------
A read with a :class:`~specivo.core.time_window.TimeWindow` keeps, at every
hop, the edges whose time is inside it, before the walk takes their far ends:
so the node limit counts only nodes in the window, and a second hop starts
only from nodes reached inside it. With ``as_of`` it also drops the edges to
an issue created later or a wiki page whose first version is later, and the
suggested links (they are not links anyone made); hub members created later
are not read at all. For a hub, the time window applies before the graph's member cap. The edges reach the clock
already filtered for the reader, so a time filter never decides anything
about an item the reader may not see, and a link to a missing target is
judged by its own time, exactly like a link to an existing one.

After the walk, :meth:`EdgeClock.finish` sets each issue node's ``status`` to
the status it had at ``as_of`` (``status_as_of``) and records the window on
the graph. ``as_of`` shows what existed then and still exists: a link
removed since is not brought back (``as_of_semantics: created_before``).
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, func, inspect, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.util import ClauseAdapter

from specivo.core.sql_ids import id_in, id_rows, values_in
from specivo.core.time_window import TimeWindow
from specivo.models.attachment import Attachment
from specivo.models.concept import ConceptMention
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.link_suggestion import EntitySuggestion
from specivo.models.lookups import IssueStatus
from specivo.models.relation import IssueRelation
from specivo.models.tag import TagLink
from specivo.models.wiki import WikiPage
from specivo.services.entity_link_concepts import KIND_MENTIONS
from specivo.services.entity_link_kinds import (
    KIND_ATTACHMENT,
    KIND_CHILD,
    KIND_COMMIT,
    KIND_PARENT,
    KIND_PULL_REQUEST,
    KIND_RELATION,
    KIND_SIMILAR,
    STORED_LINK_KINDS,
)
from specivo.services.entity_link_model import LinkGraph, LinkNode, NodeKey, _RawEdge
from specivo.services.entity_link_nodes import (
    COMMITS_KEY,
    KIND_ASSIGNED_TO,
    KIND_IN_COMPONENT,
    KIND_IN_METADATA,
    KIND_IN_SPRINT,
    KIND_TAGGED,
    KIND_TARGETS_VERSION,
)
from specivo.services.entity_link_source import wiki_created_at
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

# The issue field each structured edge stands for, as ``journal_details.prop_key`` names it.
_FIELD_OF_KIND = {
    KIND_TARGETS_VERSION: "fixed_version_id",
    KIND_IN_SPRINT: "sprint_id",
    KIND_ASSIGNED_TO: "assigned_to_id",
}
_PARENT_FIELD = "parent_id"
_STATUS_FIELD = "status_id"
_METADATA_FIELD = "issue_metadata"
# ``journal_details.property`` of a standard field, and of an imported custom field (a metadata key).
_ATTR = "attr"
_CUSTOM_FIELD = "cf"
# Keep composite binds well below asyncpg's parameter ceiling.
_HISTORY_BATCH = 1_000
_METADATA_ROWS_PER_ISSUE = 256

_Stamper = Callable[[AsyncSession, list[_RawEdge], "EdgeClock"], Awaitable[None]]


def _visible_history() -> ColumnElement[bool]:
    """History entries anyone who sees the issue may read: field changes are never in private notes."""
    return Journal.is_private.is_(False)


async def visible_parent_change(session: AsyncSession, user: User | None) -> ColumnElement[bool]:
    """Apply the issue history's visibility rule to the previous parent of each change."""
    from specivo.services.issue_service import IssueService

    from_nothing = or_(JournalDetail.old_value.is_(None), JournalDetail.old_value == "")
    if user is None:
        return or_(JournalDetail.prop_key != _PARENT_FIELD, from_nothing)
    if user.is_anonymous:
        return JournalDetail.prop_key != _PARENT_FIELD
    visible = await IssueService().visible_issues_clause(session, user)
    # An alias of its own: the callers correlate ``issues`` (the child), and
    # the previous parent must never be read as that row.
    previous = aliased(Issue, name="previous_parent")
    old_ids = select(cast(previous.id, String))
    if visible is not None:
        old_ids = old_ids.where(ClauseAdapter(inspect(previous).selectable).traverse(visible))
    return or_(JournalDetail.prop_key != _PARENT_FIELD, from_nothing, JournalDetail.old_value.in_(old_ids))


async def issue_parent_date(session: AsyncSession, user: User) -> ColumnElement[datetime]:
    """The same visible parent change used by the edge clock, as a scalar SQL expression."""
    visible = await visible_parent_change(session, user)
    change = (
        select(func.max(Journal.created_at))
        .join(JournalDetail, JournalDetail.journal_id == Journal.id)
        .where(
            Journal.issue_id == Issue.id,
            JournalDetail.property == _ATTR,
            JournalDetail.prop_key == _PARENT_FIELD,
            JournalDetail.new_value == cast(Issue.parent_id, String),
            _visible_history(),
            visible,
        )
        .correlate(Issue)
        .scalar_subquery()
    )
    return func.coalesce(change, Issue.created_at)


# ---------------------------------------------------------------------------
# Families read from their own rows
# ---------------------------------------------------------------------------


async def _by_id(session: AsyncSession, edges: list[_RawEdge], id_column: Any, at_column: Any, key: Any) -> None:
    """Set ``at`` from one row per edge: ``key(edge)`` is the row's id."""
    ids = {key(edge) for edge in edges}
    rows = await session.execute(select(id_column, at_column).where(id_in(id_column, ids)))
    times: dict[Any, datetime] = {row_id: at for row_id, at in rows}
    for edge in edges:
        edge.at = times.get(key(edge))


def _identity_id(edge: _RawEdge) -> Any:
    return edge.identity[1] if edge.identity else None


def _target_id(edge: _RawEdge) -> Any:
    return edge.target[1] if edge.target else None


async def _stored_links(session: AsyncSession, edges: list[_RawEdge], _clock: EdgeClock) -> None:
    await _by_id(session, edges, EntityLink.id, EntityLink.created_at, _identity_id)


async def _relations(session: AsyncSession, edges: list[_RawEdge], _clock: EdgeClock) -> None:
    await _by_id(session, edges, IssueRelation.id, IssueRelation.created_at, _identity_id)


async def _mentions(session: AsyncSession, edges: list[_RawEdge], _clock: EdgeClock) -> None:
    await _by_id(session, edges, ConceptMention.id, ConceptMention.created_at, _identity_id)


async def _suggestions(session: AsyncSession, edges: list[_RawEdge], _clock: EdgeClock) -> None:
    await _by_id(session, edges, EntitySuggestion.id, EntitySuggestion.created_at, _identity_id)


async def _attachments(session: AsyncSession, edges: list[_RawEdge], _clock: EdgeClock) -> None:
    await _by_id(session, edges, Attachment.id, Attachment.created_at, _target_id)


def _both_ends(edges: Iterable[_RawEdge]) -> list[tuple[_RawEdge, NodeKey, NodeKey]]:
    """``(edge, source, target)`` of the edges with both ends (a hub edge, a commit, a pull request)."""
    return [(edge, edge.source, edge.target) for edge in edges if edge.source is not None and edge.target is not None]


def _ids(nodes: Iterable[NodeKey], node_type: str) -> set[Any]:
    return {node[1] for node in nodes if node[0] == node_type}


async def _tags(session: AsyncSession, edges: list[_RawEdge], _clock: EdgeClock) -> None:
    """A tag edge's time is its ``tag_links`` row's, matched by tag and item."""
    ends = _both_ends(edges)
    items = [source for _edge, source, _tag in ends]
    rows = await session.execute(
        select(TagLink.tag_id, TagLink.issue_id, TagLink.wiki_page_id, TagLink.created_at).where(
            id_in(TagLink.tag_id, {tag[1] for _edge, _item, tag in ends}),
            or_(id_in(TagLink.issue_id, _ids(items, ISSUE)), id_in(TagLink.wiki_page_id, _ids(items, WIKI_PAGE))),
        )
    )
    times: dict[tuple[Any, NodeKey], datetime] = {}
    for tag_id, issue_id, page_id, created in rows:
        item: NodeKey = (ISSUE, issue_id) if issue_id is not None else (WIKI_PAGE, page_id)
        times[(tag_id, item)] = created
    for edge, item, tag in ends:
        edge.at = times.get((tag[1], item))


async def _development(session: AsyncSession, edges: list[_RawEdge], clock: EdgeClock) -> None:
    """Commits and pull requests a repository linked: their link row; a typed SHA: the ``commits`` metadata."""
    from specivo.models.repository import IssueCommitLink, IssuePullRequestLink

    ends = _both_ends(edges)
    commits = [end for end in ends if end[0].kind == KIND_COMMIT]
    pulls = [end for end in ends if end[0].kind == KIND_PULL_REQUEST]
    await _linked_by_repository(session, commits, IssueCommitLink, IssueCommitLink.commit_id)
    await _linked_by_repository(session, pulls, IssuePullRequestLink, IssuePullRequestLink.pull_request_id)
    typed = [edge for edge, _issue, _commit in commits if edge.at is None]
    await clock.metadata_times(typed, lambda edge: (COMMITS_KEY, _sha_of(edge)))


async def _linked_by_repository(
    session: AsyncSession, ends: list[tuple[_RawEdge, NodeKey, NodeKey]], model: Any, column: Any
) -> None:
    """Set ``at`` from the repository's link rows (``issue_commit_links`` or ``issue_pull_request_links``)."""
    pairs = {(issue[1], other[1]) for _edge, issue, other in ends if isinstance(other[1], int)}
    if not pairs:
        return
    stmt = select(model.issue_id, column, model.created_at)
    times = {}
    ordered = sorted(pairs)
    for start in range(0, len(ordered), _HISTORY_BATCH):
        batch = ordered[start : start + _HISTORY_BATCH]
        rows = await session.execute(stmt.where(tuple_(model.issue_id, column).in_(batch)))
        times.update({(issue_id, other): created for issue_id, other, created in rows})
    for edge, issue, other in ends:
        edge.at = times.get((issue[1], other[1]))


def _sha_of(edge: _RawEdge) -> str:
    """The SHA a commit edge stands for as typed: its bare node, or the fallback shown for a hidden commit."""
    for node in (edge.target, edge.fallback):
        if node is not None and isinstance(node[1], str):
            return node[1]
    return ""


async def _issue_fields(_session: AsyncSession, edges: list[_RawEdge], clock: EdgeClock) -> None:
    """Version, sprint and assignee edges: the newest change that set the issue's current value."""
    await clock.field_times(edges, lambda edge: (edge.source, _FIELD_OF_KIND[edge.kind], edge.target))


async def _hierarchy(_session: AsyncSession, edges: list[_RawEdge], clock: EdgeClock) -> None:
    """Parent and child edges: the issue's change of parent, else the child's creation (always, for pages)."""
    # identity: ("hierarchy", item type, child id, parent id)
    pairs = [(edge, edge.identity) for edge in edges if edge.identity is not None]
    issue_edges = [edge for edge, identity in pairs if identity[1] == ISSUE]
    await clock.field_times(issue_edges, _parent_change)
    pages = [(edge, (WIKI_PAGE, identity[2])) for edge, identity in pairs if identity[1] == WIKI_PAGE]
    await clock.load_created(child for _edge, child in pages)
    for edge, child in pages:
        edge.at = clock.created(child)


def _parent_change(edge: _RawEdge) -> tuple[NodeKey | None, str, NodeKey | None]:
    """``(child issue, "parent_id", parent issue)`` of a parent/child edge between two issues."""
    identity = edge.identity or ("", "", None, None)
    return (ISSUE, identity[2]), _PARENT_FIELD, (ISSUE, identity[3])


async def _metadata_values(_session: AsyncSession, edges: list[_RawEdge], clock: EdgeClock) -> None:
    """Component and metadata-value edges: the newest metadata change that added the value."""
    await clock.metadata_times(edges, lambda edge: (edge.target[1][1], edge.target[1][2]) if edge.target else ("", ""))


_FAMILIES: dict[str, _Stamper] = {
    **dict.fromkeys(STORED_LINK_KINDS, _stored_links),
    KIND_RELATION: _relations,
    KIND_MENTIONS: _mentions,
    KIND_SIMILAR: _suggestions,
    KIND_ATTACHMENT: _attachments,
    KIND_TAGGED: _tags,
    KIND_COMMIT: _development,
    KIND_PULL_REQUEST: _development,
    **dict.fromkeys(_FIELD_OF_KIND, _issue_fields),
    KIND_PARENT: _hierarchy,
    KIND_CHILD: _hierarchy,
    KIND_IN_COMPONENT: _metadata_values,
    KIND_IN_METADATA: _metadata_values,
}


# ---------------------------------------------------------------------------
# Metadata history
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _MetadataValue:
    """One parsed history snapshot, with a text fallback for truncated JSON."""

    values: dict[str, Any]
    truncated: str = ""

    @classmethod
    def from_json(cls, text: str | None) -> _MetadataValue:
        if not text:
            return cls({})
        try:
            data = json.loads(text)
        except ValueError:
            return cls({}, text.lower())
        return cls(data if isinstance(data, dict) else {})

    @classmethod
    def from_field(cls, key: str, text: str | None) -> _MetadataValue:
        return cls({key: text})

    def holds(self, key: str, value: str, *, prefix: bool) -> bool:
        raw = self.values.get(key)
        values = raw if isinstance(raw, list) else [raw]
        if self.truncated:
            return value in self.truncated
        strings = (v.strip().lower() for v in values if isinstance(v, str))
        return any(v.startswith(value) for v in strings) if prefix else value in strings


@dataclass(frozen=True)
class _MetadataChange:
    at: datetime
    previous: _MetadataValue
    current: _MetadataValue
    custom: bool = False

    def adds(self, key: str, value: str) -> bool:
        prefix = not self.custom and key == COMMITS_KEY
        return self.current.holds(key, value, prefix=prefix) and not self.previous.holds(key, value, prefix=prefix)


async def _metadata_history(
    session: AsyncSession, issues: set[int], keys: set[str]
) -> dict[int, list[_MetadataChange]]:
    """Bound the newest visible metadata changes per issue, and parse each value once."""
    ids = id_rows(Journal.issue_id, issues)
    recent = (
        select(
            Journal.created_at.label("at"),
            JournalDetail.property,
            JournalDetail.prop_key,
            JournalDetail.old_value,
            JournalDetail.new_value,
            JournalDetail.id,
            Journal.id.label("journal_id"),
        )
        .join(Journal, Journal.id == JournalDetail.journal_id)
        .where(
            Journal.issue_id == ids.c.node,
            or_(
                (JournalDetail.property == _ATTR) & (JournalDetail.prop_key == _METADATA_FIELD),
                (JournalDetail.property == _CUSTOM_FIELD) & values_in(JournalDetail.prop_key, keys),
            ),
            _visible_history(),
        )
        .order_by(Journal.created_at.desc(), Journal.id.desc(), JournalDetail.id.desc())
        .limit(_METADATA_ROWS_PER_ISSUE)
        .lateral()
    )
    rows = await session.execute(
        select(ids.c.node, recent)
        .select_from(ids.join(recent, true()))
        .order_by(ids.c.node, recent.c.at.desc(), recent.c.journal_id.desc(), recent.c.id.desc())
    )
    history: dict[int, list[_MetadataChange]] = defaultdict(list)
    for issue_id, at, prop, key, old, new, _detail_id, _journal_id in rows:
        if prop == _CUSTOM_FIELD:
            change = _MetadataChange(at, _MetadataValue.from_field(key, old), _MetadataValue.from_field(key, new), True)
        else:
            change = _MetadataChange(at, _MetadataValue.from_json(old), _MetadataValue.from_json(new))
        history[issue_id].append(change)
    return history


def _first_adding(changes: Sequence[_MetadataChange], key: str, value: str) -> datetime | None:
    return next((change.at for change in changes if change.adds(key, value)), None)


# ---------------------------------------------------------------------------
# The clock
# ---------------------------------------------------------------------------


class EdgeClock:
    """Stamps the edges of one read with their time and keeps those inside its window; caches per read."""

    def __init__(self, session: AsyncSession, window: TimeWindow, user: User | None = None) -> None:
        self.session = session
        self.window = window
        # The reader: a parent change away from an issue they may not see is not theirs to date by.
        self.user = user
        self._created: dict[NodeKey, datetime | None] = {}

    # -- creation times ------------------------------------------------------

    async def load_created(self, nodes: Iterable[NodeKey]) -> None:
        """Read when the issues and wiki pages among *nodes* were created, one query per type."""
        by_type: dict[str, set[Any]] = defaultdict(set)
        for node in nodes:
            if node[0] in (ISSUE, WIKI_PAGE) and node not in self._created:
                by_type[node[0]].add(node[1])
        dates = ((ISSUE, Issue.id, Issue.created_at), (WIKI_PAGE, WikiPage.id, wiki_created_at()))
        for node_type, id_column, created_at in dates:
            ids = by_type.get(node_type)
            if not ids:
                continue
            rows = await self.session.execute(select(id_column, created_at).where(id_in(id_column, ids)))
            found: dict[int, datetime] = {row_id: at for row_id, at in rows}
            for item_id in ids:
                self._created[(node_type, item_id)] = found.get(item_id)

    def created(self, node: NodeKey) -> datetime | None:
        return self._created.get(node)

    # -- history lookups shared by the families -------------------------------

    async def field_times(
        self, edges: Sequence[_RawEdge], what: Callable[[_RawEdge], tuple[NodeKey | None, str, NodeKey | None]]
    ) -> None:
        """Set ``at`` to the newest change of an issue field to its current value, else the issue's creation.

        ``what(edge)`` is ``(issue node, field, value node)``. One query for all of *edges*.
        """
        if not edges:
            return
        wanted: dict[int, tuple[int, str, str]] = {}
        for index, edge in enumerate(edges):
            issue, prop, value = what(edge)
            if issue is not None and value is not None:
                wanted[index] = (issue[1], prop, str(value[1]))
        times = await self._field_history(set(wanted.values())) if wanted else {}
        await self._fall_back(edges, {i: times.get(key) for i, key in wanted.items()}, what)

    async def _field_history(self, wanted: set[tuple[int, str, str]]) -> dict[tuple[int, str, str], datetime]:
        """The newest visible change to each ``(issue id, field, value)`` of *wanted*."""
        parent_rule = (
            await visible_parent_change(self.session, self.user)
            if any(key[1] == _PARENT_FIELD for key in wanted)
            else true()
        )
        stmt = (
            select(Journal.issue_id, JournalDetail.prop_key, JournalDetail.new_value, func.max(Journal.created_at))
            .join(Journal, Journal.id == JournalDetail.journal_id)
            .where(JournalDetail.property == _ATTR, _visible_history(), parent_rule)
            .group_by(Journal.issue_id, JournalDetail.prop_key, JournalDetail.new_value)
        )
        times = {}
        ordered = sorted(wanted)
        for start in range(0, len(ordered), _HISTORY_BATCH):
            batch = ordered[start : start + _HISTORY_BATCH]
            rows = await self.session.execute(
                stmt.where(
                    id_in(Journal.issue_id, {item[0] for item in batch}),
                    tuple_(Journal.issue_id, JournalDetail.prop_key, JournalDetail.new_value).in_(batch),
                )
            )
            times.update({(int(issue_id or 0), prop, value or ""): at for issue_id, prop, value, at in rows})
        return times

    async def metadata_times(self, edges: Sequence[_RawEdge], what: Callable[[_RawEdge], tuple[str, str]]) -> None:
        """Set ``at`` to the newest metadata change that added ``what(edge) = (key, value)``, else the creation.

        One query for all of *edges*: the metadata history of their issues.
        """
        if not edges:
            return
        issues = _ids((edge.source for edge in edges if edge.source is not None), ISSUE)
        history = await _metadata_history(self.session, issues, {what(edge)[0] for edge in edges})
        found: dict[int, datetime | None] = {}
        for index, edge in enumerate(edges):
            key, value = what(edge)
            changes = history.get(edge.source[1], []) if edge.source else []
            found[index] = _first_adding(changes, key, value.strip().lower())
        await self._fall_back(edges, found, lambda edge: (edge.source, "", None))

    async def _fall_back(
        self,
        edges: Sequence[_RawEdge],
        found: dict[int, datetime | None],
        what: Callable[[_RawEdge], tuple[NodeKey | None, str, NodeKey | None]],
    ) -> None:
        """Set each edge's ``at`` to what history *found*, else to its issue's creation."""
        holders = [what(edge)[0] for edge in edges]
        await self.load_created(h for i, h in enumerate(holders) if h is not None and found.get(i) is None)
        for index, edge in enumerate(edges):
            holder = holders[index]
            edge.at = found.get(index) or (self.created(holder) if holder is not None else None)

    # -- the read's hooks --------------------------------------------------------

    async def stamp(self, edges: Sequence[_RawEdge]) -> None:
        """Set ``at`` on every edge of *edges* that has none yet, one batch per family."""
        by_family: dict[_Stamper, list[_RawEdge]] = defaultdict(list)
        for edge in edges:
            stamper = _FAMILIES.get(edge.kind)
            if edge.at is None and stamper is not None:
                by_family[stamper].append(edge)
        for stamper, family in by_family.items():
            await stamper(self.session, family, self)

    async def keep(self, edges: list[_RawEdge]) -> list[_RawEdge]:
        """Stamp *edges* (already filtered for the reader) and keep those inside the window."""
        await self.stamp(edges)
        if not self.window.active:
            return edges
        if self.window.as_of is not None:
            await self.load_created(end for edge in edges for end in (edge.source, edge.target) if end is not None)
        return [edge for edge in edges if self._inside(edge)]

    def _inside(self, edge: _RawEdge) -> bool:
        if not self.window.contains(edge.at):
            return False
        if self.window.as_of is None:
            return True
        if edge.suggested or edge.kind == KIND_SIMILAR:
            return False
        return all(
            self.window.existed(self.created(end))
            for end in (edge.source, edge.target)
            if end is not None and end[0] in (ISSUE, WIKI_PAGE)
        )

    async def finish(self, graph: LinkGraph) -> None:
        """Record the window on *graph*; with ``as_of``, give each issue node the status it had then."""
        graph.window = self.window
        if self.window.as_of is None:
            return
        issues = _issue_nodes(graph)
        # Only the root can be younger than as_of (it is always kept): it had no status then.
        await self.load_created((ISSUE, issue_id) for issue_id in issues)
        issues = {i: node for i, node in issues.items() if self.window.existed(self.created((ISSUE, i)))}
        statuses = await statuses_at(self.session, set(issues), self.window.as_of)
        for issue_id, node in issues.items():
            node.status = statuses.get(issue_id, node.status)
            node.status_as_of = self.window.as_of


def _issue_nodes(graph: LinkGraph) -> dict[int, LinkNode]:
    """The issue nodes of *graph*, root included, by issue id."""
    issues: dict[int, LinkNode] = {}
    for node in (graph.root, *graph.nodes):
        key = graph.keys.get(node.ref) if node is not None else None
        if node is not None and key is not None and key[0] == ISSUE:
            issues[key[1]] = node
    return issues


async def statuses_at(session: AsyncSession, issue_ids: set[int], moment: datetime) -> dict[int, str]:
    """The name of the status each issue had at *moment*, for the issues whose status changed since.

    Two queries for all of them. The last change at or before *moment* gives
    the status then; with none, the first change after it gives its old
    value (the status the issue started with). An issue left out has had its
    current status since before *moment*.
    """
    if not issue_ids:
        return {}
    rows = await session.execute(
        select(Journal.issue_id, Journal.created_at, JournalDetail.old_value, JournalDetail.new_value)
        .join(Journal, Journal.id == JournalDetail.journal_id)
        .where(
            id_in(Journal.issue_id, issue_ids),
            JournalDetail.property == _ATTR,
            JournalDetail.prop_key == _STATUS_FIELD,
            _visible_history(),
        )
        .order_by(Journal.issue_id, Journal.created_at, Journal.id)
    )
    status_ids = _status_ids_at(rows.all(), moment)
    if not status_ids:
        return {}
    named = await session.execute(
        select(IssueStatus.id, IssueStatus.name).where(id_in(IssueStatus.id, status_ids.values()))
    )
    names: dict[int, str] = {status_id: name for status_id, name in named}
    return {issue_id: names[status_id] for issue_id, status_id in status_ids.items() if status_id in names}


def _status_ids_at(rows: Sequence[Any], moment: datetime) -> dict[int, int]:
    """``issue id -> status id`` at *moment* from status changes ``(issue, time, old, new)`` in time order."""
    then: dict[int, str | None] = {}
    for issue_id, at, old, new in rows:
        if at <= moment:
            then[issue_id] = new
        elif issue_id not in then:
            then[issue_id] = old
    return {issue_id: int(value) for issue_id, value in then.items() if value and value.isdecimal() and value.isascii()}
