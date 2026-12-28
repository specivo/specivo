"""People edges of the link graph: who wrote, commented on, edited or logged time on an issue or wiki page.

A project switches them on in ``project.settings["graph_people_edges"]``, a
list out of the values below; nothing is shown without it (the assignee edge,
``assigned_to``, is the only person edge every project has). Nothing is
stored: the edges are read live, like the assignee, each labelled with the
number of contributions it stands for:

==================  ===============  =========  =========================================
Setting value       Edge kind        From       Read from
==================  ===============  =========  =========================================
``author``          ``authored``     issue      ``issues.author_id``
``commenter``       ``commented``    issue      ``journals`` with notes the reader may read
``wiki_editor``     ``edited``       wiki page  ``wiki_contents.author_id`` (every version)
``time_logger``     ``logged_time``  issue      ``time_entries`` the reader may read
``meeting_speaker`` ``spoke_in``     meeting    ``speakers.user_id`` of meetings the reader may open
``conversation_speaker`` ``wrote_in`` chat      ``speakers.user_id`` of chats the reader may open
==================  ===============  =========  =========================================

Each edge points from the item at the ``user`` hub; its ``at`` is the newest
contribution it counts (for ``spoke_in``, the meeting's start;
``entity_link_speakers``, which also says who may see it;
``wrote_in`` is ``entity_link_writers``). With a time window only the contributions inside it
count (with ``as_of``, those made by then), so the count, ``at`` and whether
the edge exists at all follow the window.

Who may see what
----------------
- The anonymous reader is never shown people (:func:`shows_people`, the same
  rule as the ``by`` of a link's provenance).
- A comment counts only when the reader may read it: a private note needs
  *View private notes* in its project, or to be the reader's own
  (``JournalService.readable_clause``).
- Logged time counts only where the reader may read the entries
  (``view_time_entries``, ``TimeEntryService.visible_entries_clause_any``,
  which also honours "own entries only" roles).
- Members of a person (``user:alex`` as a root) and their ``degree`` count
  only items the reader may see, in SQL, so a hidden issue or page never
  shows up in a number.
- The setting of the item's own project decides, item by item.
- Whether a person can still sign in (``inactive``) is shown only to a reader
  who may list every user (:func:`shows_status`); in a restricted directory
  the status would tell more than the names the reader may list.
- A person's ``degree`` follows the read's ``as_of`` like every other hub
  degree: only issues created by then count (``TimeWindow.created_clause``).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, false, func, literal, select, true, union
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services import private_note_access
from specivo.services.entity_link_conversation_type import CONVERSATION
from specivo.services.entity_link_model import LinkNode, NodeKey, _RawEdge, ids_of
from specivo.services.entity_link_speakers import KIND_SPOKE_IN, SpeakerReader
from specivo.services.entity_link_writers import KIND_WROTE_IN, WriterReader

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.services.entity_link_nodes import HubReader

#: The ``project.settings`` entry listing the people edges a project shows; off (empty) unless set.
PEOPLE_EDGES_SETTING = "graph_people_edges"

AUTHOR = "author"
COMMENTER = "commenter"
WIKI_EDITOR = "wiki_editor"
TIME_LOGGER = "time_logger"
MEETING_SPEAKER = "meeting_speaker"
CONVERSATION_SPEAKER = "conversation_speaker"
#: Every value the setting takes, in the order the form and the API list them.
PEOPLE_EDGE_VALUES: tuple[str, ...] = (
    AUTHOR,
    COMMENTER,
    WIKI_EDITOR,
    TIME_LOGGER,
    MEETING_SPEAKER,
    CONVERSATION_SPEAKER,
)

KIND_AUTHORED = "authored"
KIND_COMMENTED = "commented"
KIND_EDITED = "edited"
KIND_LOGGED_TIME = "logged_time"
#: Setting value -> the edge kind it switches on.
KIND_OF_VALUE: dict[str, str] = {
    AUTHOR: KIND_AUTHORED,
    COMMENTER: KIND_COMMENTED,
    WIKI_EDITOR: KIND_EDITED,
    TIME_LOGGER: KIND_LOGGED_TIME,
    MEETING_SPEAKER: KIND_SPOKE_IN,
    CONVERSATION_SPEAKER: KIND_WROTE_IN,
}
VALUE_OF_KIND = {kind: value for value, kind in KIND_OF_VALUE.items()}
PEOPLE_KINDS = frozenset(KIND_OF_VALUE.values())
#: The kinds read from core tables in one statement each; the others are read from what was said.
_ROW_KINDS = PEOPLE_KINDS - {KIND_SPOKE_IN, KIND_WROTE_IN}

_ISSUE = "issue"
_WIKI_PAGE = "wiki_page"
_MEETING = "meeting"
_USER = "user"
#: The item type each kind's edges start from.
ITEM_TYPE_OF_KIND = {
    KIND_AUTHORED: _ISSUE,
    KIND_COMMENTED: _ISSUE,
    KIND_EDITED: _WIKI_PAGE,
    KIND_LOGGED_TIME: _ISSUE,
    KIND_SPOKE_IN: _MEETING,
    KIND_WROTE_IN: CONVERSATION,
}


def people_edge_values(settings: dict[str, Any] | None) -> tuple[str, ...]:
    """The known people-edge values a project with these *settings* lists, in the canonical order."""
    raw = (settings or {}).get(PEOPLE_EDGES_SETTING)
    if not isinstance(raw, list):
        return ()
    return tuple(value for value in PEOPLE_EDGE_VALUES if value in raw)


def people_edge_kinds(settings: dict[str, Any] | None) -> frozenset[str]:
    """The edge kinds a project with these *settings* shows."""
    return frozenset(KIND_OF_VALUE[v] for v in people_edge_values(settings))


def shows_people(user: User) -> bool:
    """Whether *user* may be shown people at all: anyone but the anonymous user.

    The one rule for people in graph reads: the user hub, the people edges and
    the ``by`` of a link's provenance all follow it.
    """
    return not user.is_anonymous


async def listable_people(session: AsyncSession, user: User, person_ids: Iterable[int]) -> set[int]:
    """Those of *person_ids* *user* may be shown: none for the anonymous user, else the directory's rule.

    The user directory (``visible_users_clause``) of the reader and, for an
    agent, of the person it acts for (``nameable_users.listable_by_viewers``).
    """
    from specivo.services.nameable_users import listable_by_viewers

    ids = set(person_ids)
    if not ids or not shows_people(user):
        return set()
    return set(await listable_by_viewers(session, user, ids))


async def decide_people(
    session: AsyncSession, user: User, nodes: Iterable[NodeKey], visible: dict[NodeKey, bool]
) -> set[NodeKey]:
    """Put in *visible* whether *user* may see each user node among *nodes* (:func:`listable_people`); return them."""
    people = {node for node in nodes if node[0] == _USER}
    listed = await listable_people(session, user, {node[1] for node in people})
    visible.update({node: node[1] in listed for node in people})
    return people


# A user who can no longer sign in: shown with this status, their history kept.
INACTIVE = "inactive"
_INACTIVE_STATUSES = frozenset({"locked", "deactivated"})


async def shows_status(session: AsyncSession, user: User) -> bool:
    """Whether *user* may be told that a person can no longer sign in (``inactive``).

    Only a reader who may list every user (``sees_all_users``) and, for an
    agent, whose person may too (``nameable_users.viewers``): with a
    restricted directory the status stays hidden, as on the people pages.
    """
    from specivo.services.nameable_users import viewers
    from specivo.services.user_listing import sees_all_users

    if not shows_people(user):
        return False
    for viewer in await viewers(session, user):
        if not await sees_all_users(session, viewer):
            return False
    return True


async def describe_people(
    session: AsyncSession, person_ids: Iterable[int], *, statuses: bool
) -> dict[NodeKey, LinkNode]:
    """The ``user:<login>`` nodes of *person_ids* (already visible to the reader).

    With *statuses* (:func:`shows_status` of the reader), inactive people say
    so; without, no node carries a status.
    """
    ids = set(person_ids)
    if not ids:
        return {}
    rows = await session.execute(select(User.id, User.login, User.display_name, User.status).where(User.id.in_(ids)))
    return {
        (_USER, user_id): LinkNode(
            f"{_USER}:{login}",
            _USER,
            display_name or login,
            INACTIVE if statuses and status in _INACTIVE_STATUSES else None,
            None,
        )
        for user_id, login, display_name, status in rows
    }


async def frontier_people_edges(
    hubs: HubReader, nodes: Iterable[NodeKey], direction: str, kinds: frozenset[str], cap: int
) -> list[_RawEdge]:
    """The people edges of the items among *nodes*, one query per kind for all of them.

    People edges point out of an item, so a read of ``direction="in"`` has none.
    """
    if direction == "in" or not kinds & PEOPLE_KINDS:
        return []
    edges, hit = await hubs.people.item_edges(nodes, kinds, cap)
    hubs.capped = hubs.capped or hit
    return edges


def people_edge(kind: str, item: NodeKey, person_id: int, count: int, at: datetime | None) -> _RawEdge:
    """The edge from *item* to the person, labelled with the number of contributions it stands for."""
    person: NodeKey = (_USER, person_id)
    return _RawEdge(item, person, kind, label=str(count), identity=(kind, item, person), at=at)


# ---------------------------------------------------------------------------
# Contributions: (item, person, at, project) rows of each kind
# ---------------------------------------------------------------------------


# (item, person, at, project) rows; the item is an issue or a wiki page, by kind.
_Rows = Select[Any, Any, Any, Any]


def _base(kind: str) -> _Rows:
    """Every contribution of *kind*, before the reader, the window and the project setting narrow it."""
    if kind == KIND_AUTHORED:
        return select(
            Issue.id.label("item"),
            Issue.author_id.label("person"),
            Issue.created_at.label("at"),
            Issue.project_id.label("project"),
        )
    if kind == KIND_COMMENTED:
        return select(
            Journal.issue_id.label("item"),
            Journal.user_id.label("person"),
            Journal.created_at.label("at"),
            Journal.project_id.label("project"),
        ).where(Journal.issue_id.is_not(None), func.length(func.btrim(func.coalesce(Journal.notes, ""))) > 0)
    if kind == KIND_EDITED:
        return (
            select(
                WikiContent.page_id.label("item"),
                WikiContent.author_id.label("person"),
                WikiContent.created_at.label("at"),
                Wiki.project_id.label("project"),
            )
            .join(WikiPage, WikiPage.id == WikiContent.page_id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(WikiPage.deleted_at.is_(None))
        )
    return select(
        TimeEntry.issue_id.label("item"),
        TimeEntry.user_id.label("person"),
        TimeEntry.created_at.label("at"),
        TimeEntry.project_id.label("project"),
    ).where(TimeEntry.issue_id.is_not(None))


_AT_COLUMN: dict[str, Any] = {
    KIND_AUTHORED: Issue.created_at,
    KIND_COMMENTED: Journal.created_at,
    KIND_EDITED: WikiContent.created_at,
    KIND_LOGGED_TIME: TimeEntry.created_at,
}
_PERSON_COLUMN: dict[str, Any] = {
    KIND_AUTHORED: Issue.author_id,
    KIND_COMMENTED: Journal.user_id,
    KIND_EDITED: WikiContent.author_id,
    KIND_LOGGED_TIME: TimeEntry.user_id,
}
_PROJECT_COLUMN: dict[str, Any] = {
    KIND_AUTHORED: Issue.project_id,
    KIND_COMMENTED: Journal.project_id,
    KIND_EDITED: Wiki.project_id,
    KIND_LOGGED_TIME: TimeEntry.project_id,
}


class PeopleReader:
    """The people edges one reader may see; the people half of a ``HubReader`` (which owns the window)."""

    def __init__(self, hubs: HubReader) -> None:
        self.hubs = hubs
        self.session: AsyncSession = hubs.session
        self.user: User = hubs.user
        self._enabled: dict[str, list[int]] = {}
        self._settings: dict[int, list[Any]] | None = None
        self._private_notes: ColumnElement[bool] | None = None
        self._entries_loaded = False
        self._entries: ColumnElement[bool] | None = None
        self._statuses: bool | None = None
        self.speakers = SpeakerReader(self)
        self.writers = WriterReader(self)

    # -- what the reader may count ----------------------------------------------

    async def enabled_projects(self, kind: str) -> list[int]:
        """The projects that switched *kind* on, read once per reader.

        Logged time counts only where the time tracking module is on too.
        """
        if kind not in self._enabled:
            ids = {project for project, values in (await self._switched_on()).items() if VALUE_OF_KIND[kind] in values}
            if kind == KIND_LOGGED_TIME and ids:
                from specivo.services.permission_service import projects_with_module

                ids = await projects_with_module(self.session, ids, "time_tracking")
            self._enabled[kind] = sorted(ids)
        return self._enabled[kind]

    async def _switched_on(self) -> dict[int, list[Any]]:
        """The people edges of every project that shows any, read once for all kinds."""
        if self._settings is None:
            setting = Project.settings[PEOPLE_EDGES_SETTING]
            rows = await self.session.execute(
                select(Project.id, setting).where(Project.settings.has_key(PEOPLE_EDGES_SETTING))
            )
            self._settings = {project: values for project, values in rows if isinstance(values, list)}
        return self._settings

    async def named(self, user_ids: Iterable[int]) -> set[int]:
        """The real people among *user_ids* that every viewer may list (no anonymous user)."""
        from specivo.services.nameable_users import listable_by_viewers

        listed = await listable_by_viewers(self.session, self.user, set(user_ids))
        return {uid for uid, person in listed.items() if not person.is_anonymous}

    async def statuses_visible(self) -> bool:
        """Whether the reader is shown who can no longer sign in (:func:`shows_status`), read once."""
        if self._statuses is None:
            self._statuses = await shows_status(self.session, self.user)
        return self._statuses

    async def describe(self, person_ids: Iterable[int]) -> dict[NodeKey, LinkNode]:
        """The user nodes of *person_ids* for this reader (:func:`describe_people`)."""
        ids = set(person_ids)
        if not ids:
            return {}
        return await describe_people(self.session, ids, statuses=await self.statuses_visible())

    async def _readable_notes(self) -> ColumnElement[bool]:
        """Journals the reader may count, with note rights loaded for the enabled projects in one batch."""
        if self._private_notes is None:
            ids = await self.enabled_projects(KIND_COMMENTED)
            grants = await private_note_access.grants_for_projects(self.session, self.user, ids)
            self._private_notes = grants.clause()
        return self._private_notes

    async def _readable_entries(self) -> ColumnElement[bool] | None:
        """The time entries the reader may read (``view_time_entries``); None: every one."""
        if not self._entries_loaded:
            from specivo.services.time_entry_service import TimeEntryService

            self._entries = await TimeEntryService().visible_entries_clause_any(self.session, self.user)
            self._entries_loaded = True
        return self._entries

    async def contributions(self, kind: str) -> _Rows:
        """The contributions of *kind* the reader may count, inside the read's window, in enabled projects."""
        stmt = _base(kind).where(
            _PROJECT_COLUMN[kind].in_(await self.enabled_projects(kind)),
            self.hubs.window.clause(_AT_COLUMN[kind]),
            _PERSON_COLUMN[kind].not_in(select(User.id).where(User.is_anonymous.is_(True))),
        )
        if kind == KIND_COMMENTED:
            stmt = stmt.where(await self._readable_notes())
        elif kind == KIND_LOGGED_TIME:
            entries = await self._readable_entries()
            if entries is not None:
                stmt = stmt.where(entries)
        return stmt

    async def _items_visible(self, kind: str, rows: Any) -> ColumnElement[bool]:
        """The items of *rows* (a contributions subquery) that the reader may see."""
        if ITEM_TYPE_OF_KIND[kind] == _ISSUE:
            clause = await self.hubs.issue_clause()
            return true() if clause is None else rows.c.item.in_(select(Issue.id).where(clause))
        readable = await self.hubs.wikis_readable(set(await self.enabled_projects(kind)))
        return rows.c.project.in_(sorted(readable)) if readable else false()

    # -- reads ----------------------------------------------------------------------

    async def item_edges(
        self, nodes: Iterable[NodeKey], kinds: Iterable[str], limit: int
    ) -> tuple[list[_RawEdge], bool]:
        """The people edges of the issues, pages, meetings and chats among *nodes* (the reader filters the items).

        One read per kind. At most *limit* people per item and kind, those with the most
        contributions first. Returns the edges and whether an item had more.
        """
        if not shows_people(self.user):
            return [], False
        edges: list[_RawEdge] = []
        hit = False
        nodes = list(nodes)
        for kind in sorted(set(kinds) & PEOPLE_KINDS):
            ids = ids_of(nodes, ITEM_TYPE_OF_KIND[kind])
            if ids:
                found, kind_hit = await self._edges_of_kind(kind, ids, limit)
                edges.extend(found)
                hit = hit or kind_hit
        return edges, hit

    async def _edges_of_kind(self, kind: str, ids: set[int], limit: int) -> tuple[list[_RawEdge], bool]:
        if kind == KIND_SPOKE_IN:
            return await self.speakers.item_edges(ids, limit)
        if kind == KIND_WROTE_IN:
            return await self.writers.item_edges(ids, limit)
        return await self._kind_edges(kind, ids, limit)

    async def _kind_edges(self, kind: str, ids: set[int], limit: int) -> tuple[list[_RawEdge], bool]:
        """The people edges of one *kind* from the items *ids*: at most *limit* per item, most contributions first."""
        item_type = ITEM_TYPE_OF_KIND[kind]
        rows = (await self.contributions(kind)).subquery()
        count = func.count()
        grouped = (
            select(
                rows.c.item,
                rows.c.person,
                count.label("n"),
                func.max(rows.c.at).label("at"),
                func.row_number().over(partition_by=rows.c.item, order_by=(count.desc(), rows.c.person)).label("rank"),
            )
            .where(rows.c.item.in_(ids), await self._items_visible(kind, rows))
            .group_by(rows.c.item, rows.c.person)
            .subquery()
        )
        found = (
            await self.session.execute(
                select(grouped.c.item, grouped.c.person, grouped.c.n, grouped.c.at, grouped.c.rank)
                .where(grouped.c.rank <= limit + 1)
                .order_by(grouped.c.item, grouped.c.rank)
            )
        ).all()
        hit = any(rank > limit for *_rest, rank in found)
        edges = [
            people_edge(kind, (item_type, item), person, n, at) for item, person, n, at, rank in found if rank <= limit
        ]
        return edges, hit

    async def member_edges(self, person_id: int, kinds: Iterable[str], cap: int) -> list[_RawEdge]:
        """The items the reader may see that *person_id* worked on, newest first, at most *cap* per kind."""
        if not shows_people(self.user):
            return []
        edges: list[_RawEdge] = []
        if KIND_SPOKE_IN in kinds:
            edges.extend(await self.speakers.member_edges(person_id, cap))
        if KIND_WROTE_IN in kinds:
            edges.extend(await self.writers.member_edges(person_id, cap))
        for kind in sorted(set(kinds) & _ROW_KINDS):
            rows = (await self.contributions(kind)).subquery()
            found = (
                await self.session.execute(
                    select(rows.c.item, func.count(), func.max(rows.c.at))
                    .where(rows.c.person == person_id, await self._items_visible(kind, rows))
                    .group_by(rows.c.item)
                    .order_by(func.max(rows.c.at).desc(), rows.c.item.desc())
                    .limit(cap)
                )
            ).all()
            self.hubs.count_cap(found, cap)
            item_type = ITEM_TYPE_OF_KIND[kind]
            edges.extend(people_edge(kind, (item_type, item), person_id, count, at) for item, count, at in found)
        return edges

    async def degrees(self, person_ids: Iterable[int], kinds: Iterable[str], *, assigned: bool) -> dict[int, int]:
        """How many items the reader may see point at each person, over *kinds* (and the assignee when *assigned*).

        One query: an item that points at a person through several kinds counts once.
        """
        ids = sorted(set(person_ids))
        counts = dict.fromkeys(ids, 0)
        if not ids or not shows_people(self.user):
            return counts
        if KIND_SPOKE_IN in kinds:
            # Meetings are items of their own type: their count adds to the union's.
            counts.update(await self.speakers.degrees(ids))
        if KIND_WROTE_IN in kinds:
            for person, chats in (await self.writers.degrees(ids)).items():
                counts[person] += chats
        parts: list[Any] = []
        for kind in sorted(set(kinds) & _ROW_KINDS):
            rows = (await self.contributions(kind)).subquery()
            parts.append(
                select(
                    rows.c.person.label("person"),
                    literal(ITEM_TYPE_OF_KIND[kind]).label("item_type"),
                    rows.c.item.label("item"),
                ).where(rows.c.person.in_(ids), await self._items_visible(kind, rows))
            )
        if assigned:
            clause = await self.hubs.issue_clause()
            assignees = select(
                Issue.assigned_to_id.label("person"), literal(_ISSUE).label("item_type"), Issue.id.label("item")
            ).where(Issue.assigned_to_id.in_(ids), self.hubs.window.created_clause(Issue.created_at))
            parts.append(assignees if clause is None else assignees.where(clause))
        if not parts:
            return counts
        compound: Any = union(*parts) if len(parts) > 1 else parts[0].distinct()
        joined = compound.subquery()
        for person, count in await self.session.execute(
            select(joined.c.person, func.count()).group_by(joined.c.person)
        ):
            counts[person] += count
        return counts
