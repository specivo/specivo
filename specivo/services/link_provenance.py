"""The provenance of each edge a link graph read returns: its id, where it came from, and who confirmed it.

Every edge with a row of its own (a stored link in ``entity_links``, a
relation, a concept mention, a decision's link or its source, a meeting's
link or a passage link) gets an ``id`` (``link:12``, ``relation:7``,
``mention:31``, ``decision_link:4``, ``decided_in:9``, ``meeting_link:3``,
``passage_link:5``) and ``provenance``; edges read live without a row
(parent and child, a decision superseding another, a meeting's version or
sprint, attachments, commits, hubs, suggestions) carry neither. Only links, relations and mentions can be
reviewed (``link_review``): a decision's links belong to the decision log. :func:`fill`
does it for all the edges of a read in a few batched queries, after the reader
has decided what may be seen.

The read shape (``provenance``)
-------------------------------
``origin`` and ``detail`` (rule, model or importer), ``confirmation``
(:func:`specivo.services.provenance.confirmation`) and ``confirmed_at``
always; for a reader who may be shown people (anyone but the anonymous user,
``entity_link_people.shows_people``, the rule of the people nodes) also:

- ``by``: the login of whoever made it; for a text link, the author of the
  text (the comment's, the issue's, or the wiki page's latest version's);
- ``agent``: ``{"client": ..., "key": ...}``, the agent session's client name
  and the API key's label, for a write through a key;
- ``on_behalf_of``: the login of the person an agent or a model run acted
  for, or ``"unknown"`` when that was not recorded (an older row, or a person
  since deleted); ``autonomous: true`` instead for a run nobody started;
- ``confirmed_by`` and ``confirmed_on_behalf_of``: the logins of whoever
  accepted it, and of the person an agent accepted it for;
- ``rejected_by`` and ``rejected_on_behalf_of``: the same for a rejected
  concept mention (``rejected_at`` is shown to every reader, as
  ``confirmed_at`` is).

The anonymous reader gets none of those, so no read names a person to it.
Every other reader is shown a login only when the user directory lets them
list that user (``visible_users_clause``), and for an agent acting for a
person, only when that person may list the user too (the stricter of the two,
``nameable_users.listable_by_viewers``). A user hidden from the reader
is :data:`HIDDEN_PERSON` (``"a person"``) in ``by``, ``on_behalf_of``,
``confirmed_by``, ``confirmed_on_behalf_of``, ``rejected_by`` and
``rejected_on_behalf_of``: the reader learns that
someone did it, never who.

Text for agents and people
--------------------------
:func:`note` is the short marker the compact MCP format and the ``Links to:``
lines append (``{rule:glossary}``, ``{llm 0.72 unconfirmed}``,
``{agent for alex}``); :func:`describe_label` is the sentence the Links block
shows ("added by claude-code on behalf of alex").
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from specivo.core.sql_ids import id_in
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.concept import ConceptMention
from specivo.models.decision import Decision, DecisionLink
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.meeting import MeetingLink
from specivo.models.passage_link import PassageLink
from specivo.models.provenance import (
    ORIGIN_AGENT,
    ORIGIN_IMPORT,
    ORIGIN_LLM,
    ORIGIN_PERSON,
    ORIGIN_RULE,
    ORIGIN_SIMILARITY,
    ORIGIN_TEXT,
    ORIGIN_UNKNOWN,
    ORIGINS,
)
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.models.wiki import WikiContent
from specivo.services import provenance
from specivo.services.entity_link_people import shows_people

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.entity_link_model import LinkEdge, LinkGraph, _RawEdge

#: The id prefix of an edge, by the first part of its raw identity.
EDGE_PREFIX_LINK = "link"
EDGE_PREFIX_RELATION = "relation"
EDGE_PREFIX_MENTION = "mention"
EDGE_PREFIX_DECISION_LINK = "decision_link"
EDGE_PREFIX_DECIDED_IN = "decided_in"
EDGE_PREFIX_MEETING_LINK = "meeting_link"
EDGE_PREFIX_PASSAGE_LINK = "passage_link"
_PREFIX_OF_IDENTITY = {
    "text": EDGE_PREFIX_LINK,
    "relation": EDGE_PREFIX_RELATION,
    "mentions": EDGE_PREFIX_MENTION,
    "decision_link": EDGE_PREFIX_DECISION_LINK,
    "decided_in": EDGE_PREFIX_DECIDED_IN,
    "meeting_link": EDGE_PREFIX_MEETING_LINK,
    "passage_link": EDGE_PREFIX_PASSAGE_LINK,
}
#: The table of each edge prefix that can be reviewed (confirmed or rejected).
MODEL_OF_PREFIX: dict[str, Any] = {
    EDGE_PREFIX_LINK: EntityLink,
    EDGE_PREFIX_RELATION: IssueRelation,
    EDGE_PREFIX_MENTION: ConceptMention,
}
#: The table of every edge prefix with provenance: the reviewable ones and the decision log's.
_PROVENANCE_MODEL_OF_PREFIX: dict[str, Any] = {
    **MODEL_OF_PREFIX,
    EDGE_PREFIX_DECISION_LINK: DecisionLink,
    EDGE_PREFIX_DECIDED_IN: Decision,
    EDGE_PREFIX_MEETING_LINK: MeetingLink,
    EDGE_PREFIX_PASSAGE_LINK: PassageLink,
}
#: Confirmation states that count as confirmed for ``filter={"confirmed": ...}`` (see :func:`matches_confirmed`).
CONFIRMED_PERSON = "person"
CONFIRMED_AGENT_FOR_USER = "agent_for_user"
CONFIRMED_ANY = "any"
CONFIRMED_VALUES = (CONFIRMED_PERSON, CONFIRMED_AGENT_FOR_USER, CONFIRMED_ANY)
_NOT_CONFIRMED = frozenset({provenance.CONFIRMATION_UNCONFIRMED, provenance.CONFIRMATION_REJECTED})
_CONFIRMED_BY_A_PERSON = frozenset({provenance.CONFIRMATION_EXPLICIT, provenance.CONFIRMATION_CONFIRMED})

UNKNOWN_PERSON = "unknown"
#: The person of a provenance field that the reader may not list (user directory): named nowhere.
HIDDEN_PERSON = "a person"


def edge_id(identity: tuple[Any, ...] | None) -> str | None:
    """``link:12``, ``relation:7``, ``mention:31``, ``decision_link:4``, ``passage_link:5``...; None without a row."""
    if not identity or len(identity) != 2:
        return None
    prefix = _PREFIX_OF_IDENTITY.get(identity[0])
    return None if prefix is None else f"{prefix}:{identity[1]}"


def parse_edge_id(text: str, models: dict[str, Any] = MODEL_OF_PREFIX) -> tuple[str, int] | None:
    """``(prefix, row id)`` of a reviewable edge id such as ``mention:31`` (of *models*); None when it is not one."""
    prefix, sep, raw_id = (text or "").strip().partition(":")
    if not sep or prefix not in models or not raw_id.isdigit() or len(raw_id) > 18:
        return None
    return prefix, int(raw_id)


# ---------------------------------------------------------------------------
# Filling a read
# ---------------------------------------------------------------------------


async def fill(session: AsyncSession, reader: User, pairs: Iterable[tuple[_RawEdge, LinkEdge]]) -> None:
    """Give every edge with a row its ``id`` and ``provenance``, as *reader* may see it."""
    by_prefix: dict[str, dict[int, list[LinkEdge]]] = defaultdict(lambda: defaultdict(list))
    for raw, edge in pairs:
        edge.id = edge_id(raw.identity)
        parsed = parse_edge_id(edge.id, _PROVENANCE_MODEL_OF_PREFIX) if edge.id is not None else None
        if parsed is not None:
            by_prefix[parsed[0]][parsed[1]].append(edge)
    if not by_prefix:
        return
    rows: dict[tuple[str, int], Any] = {}
    for prefix, ids in by_prefix.items():
        model = _PROVENANCE_MODEL_OF_PREFIX[prefix]
        for row in (await session.execute(select(model).where(id_in(model.id, sorted(ids))))).scalars():
            rows[(prefix, row.id)] = row
    people = shows_people(reader)
    names = await _Names.load(session, rows.values(), reader=reader)
    passage_names = await _passage_names(
        session, reader, [r for r in rows.values() if isinstance(r, PassageLink)], names
    )
    for (prefix, row_id), row in rows.items():
        shape = shape_of(row, passage_names[row_id] if prefix == EDGE_PREFIX_PASSAGE_LINK else names, people=people)
        for edge in by_prefix[prefix][row_id]:
            edge.provenance = shape
            # Kept on the edge, not in the shape: the person may be hidden from this reader.
            edge.confirmed_for_person = row.confirmed_on_behalf_of_id is not None


async def _passage_names(
    session: AsyncSession, reader: User, links: list[PassageLink], names: _Names
) -> dict[int, _Names]:
    """The graph's passage provenance uses the project of the source meeting or chat for every edge."""
    from specivo.services.meeting_participants import actor_roles
    from specivo.services.nameable_users import names_members
    from specivo.services.passage_link_reads import links_by_home_project

    out = dict.fromkeys((link.id for link in links), _Names())
    groups = await links_by_home_project(session, links)
    for project_id, group in groups.items():
        visible = names
        if not await names_members(session, project_id, reader, allow_public=True):
            visible = _Names()
            visible.logins = await actor_roles(session, reader, {uid for link in group for uid in _people_of(link)})
        out.update(dict.fromkeys((link.id for link in group), visible))
    return out


async def shape_for(session: AsyncSession, reader: User, row: Any) -> dict[str, Any]:
    """The read shape of one stored row for *reader* (the answer of a confirm or reject)."""
    people = shows_people(reader)
    return shape_of(row, await _Names.load(session, [row], reader=reader), people=people)


async def shapes_for(session: AsyncSession, reader: User, rows: Iterable[Any]) -> list[dict[str, Any]]:
    """The read shapes of several stored rows for *reader*, in their order, with the names read in one batch.

    For any table with ``ProvenanceMixin``, not only link edges (a decision, a decision's links).
    """
    rows = list(rows)
    if not rows:
        return []
    people = shows_people(reader)
    names = await _Names.load(session, rows, reader=reader)
    return [shape_of(row, names, people=people) for row in rows]


def shape_of(row: Any, names: _Names, *, people: bool) -> dict[str, Any]:
    """The read shape of one stored row (see the module docstring); only non-empty values."""
    derived = provenance.describe(row)
    out: dict[str, Any] = {"origin": derived["origin"]}
    if derived["detail"]:
        out["detail"] = derived["detail"]
    acting = derived["acting"]
    if acting == provenance.ACTING_AUTONOMOUS:
        out["autonomous"] = True
    if people:
        _add_people(out, row, derived, names)
    out["confirmation"] = derived["confirmation"]
    if derived["confirmed_at"] is not None:
        out["confirmed_at"] = derived["confirmed_at"].isoformat()
    if derived["rejected_at"] is not None:
        out["rejected_at"] = derived["rejected_at"].isoformat()
    return out


def _add_people(out: dict[str, Any], row: Any, derived: dict[str, Any], names: _Names) -> None:
    by = names.login(derived["by_id"]) or names.text_author(row)
    if by:
        out["by"] = by
    agent = names.agent(derived["api_key_id"], derived["agent_session_id"])
    if agent:
        out["agent"] = agent
    if derived["acting"] == provenance.ACTING_ON_BEHALF_OF:
        out["on_behalf_of"] = names.login(derived["on_behalf_of_id"]) or UNKNOWN_PERSON
    elif derived["acting"] == provenance.ACTING_UNKNOWN:
        out["on_behalf_of"] = UNKNOWN_PERSON
    confirmed_by = names.login(derived["confirmed_by_id"])
    if confirmed_by:
        out["confirmed_by"] = confirmed_by
    for name in ("confirmed_on_behalf_of", "rejected_by", "rejected_on_behalf_of"):
        login = names.login(derived[f"{name}_id"])
        if login:
            out[name] = login


def _people_of(row: Any) -> set[int]:
    ids = (
        row.created_by_id,
        row.created_on_behalf_of_id,
        row.confirmed_by_id,
        row.confirmed_on_behalf_of_id,
        getattr(row, "rejected_by_id", None),
        getattr(row, "rejected_on_behalf_of_id", None),
    )
    return {i for i in ids if i is not None}


async def _lookup(
    session: AsyncSession, id_column: Any, value_column: Any, ids: Iterable[int | None]
) -> dict[int, Any]:
    """``{id: value}`` for the non-null *ids*, empty values left out; no query when there are none."""
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    rows = await session.execute(select(id_column, value_column).where(id_in(id_column, wanted)))
    return {row_id: value for row_id, value in rows if value}


async def _listable_logins(session: AsyncSession, reader: User, ids: Iterable[int | None]) -> dict[int, str]:
    """``{id: login}`` of the users among *ids* that *reader*, and the person an agent acts for, may both list.

    One statement with the directory clause (``visible_users_clause``) of each viewer.
    """
    from specivo.services.nameable_users import listable_by_viewers

    listed = await listable_by_viewers(session, reader, {i for i in ids if i is not None})
    return {user_id: user.login for user_id, user in listed.items() if user.login}


async def _text_authors(session: AsyncSession, links: list[EntityLink]) -> dict[int, int]:
    """The author of each text link's text (by link id): the comment's, the issue's, or the page's latest version's."""
    sources = (
        ("journal", _sources_of(links, "source_journal_id")),
        ("issue", _sources_of(links, "source_issue_id")),
        ("page", _sources_of(links, "source_wiki_page_id")),
    )
    out: dict[int, int] = {}
    for kind, by_link in sources:
        authors = await _AUTHOR_READERS[kind](session, set(by_link.values())) if by_link else {}
        out.update({link_id: authors[source] for link_id, source in by_link.items() if source in authors})
    return out


def _sources_of(links: list[EntityLink], column: str) -> dict[int, int]:
    """``{link id: source id}`` for the links written in that kind of text."""
    return {link.id: source for link in links if (source := getattr(link, column)) is not None}


async def _journal_authors(session: AsyncSession, ids: set[int]) -> dict[int, Any]:
    return await _lookup(session, Journal.id, Journal.user_id, ids)


async def _issue_authors(session: AsyncSession, ids: set[int]) -> dict[int, Any]:
    return await _lookup(session, Issue.id, Issue.author_id, ids)


async def _page_authors(session: AsyncSession, ids: set[int]) -> dict[int, Any]:
    latest = (
        select(WikiContent.page_id, func.max(WikiContent.version).label("version"))
        .where(id_in(WikiContent.page_id, ids))
        .group_by(WikiContent.page_id)
        .subquery()
    )
    stmt = select(WikiContent.page_id, WikiContent.author_id).join(
        latest, (latest.c.page_id == WikiContent.page_id) & (latest.c.version == WikiContent.version)
    )
    return {page_id: author for page_id, author in await session.execute(stmt) if author is not None}


_AUTHOR_READERS: dict[str, Callable[[AsyncSession, set[int]], Awaitable[dict[int, Any]]]] = {
    "journal": _journal_authors,
    "issue": _issue_authors,
    "page": _page_authors,
}


async def _key_labels(session: AsyncSession, reader: User, ids: Iterable[int | None]) -> dict[int, str]:
    """The labels of the API keys *ids* that *reader* owns, or all of them for an instance administrator."""
    from specivo.services.api_key_scope import is_global_admin

    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    stmt = select(ApiKey.id, ApiKey.name).where(ApiKey.id.in_(wanted))
    if not is_global_admin(reader):
        stmt = stmt.where(ApiKey.user_id == reader.id)
    return {key_id: name for key_id, name in await session.execute(stmt) if name}


class _Names:
    """Logins, agent names and text authors of a batch of rows, read in a few queries."""

    def __init__(self) -> None:
        self.logins: dict[int, str] = {}
        self.hidden: set[int] = set()  # users the reader asked about but may not list
        self.keys: dict[int, str] = {}
        self.clients: dict[int, str] = {}
        self.text_authors: dict[int, int] = {}  # entity_links.id -> author user id

    @classmethod
    async def load(cls, session: AsyncSession, rows: Iterable[Any], *, reader: User) -> _Names:
        """The names *reader* may be shown: none for the anonymous user; a key's label only to its owner or an admin."""
        names = cls()
        if not shows_people(reader):
            return names
        rows = list(rows)
        names.text_authors = await _text_authors(
            session, [r for r in rows if isinstance(r, EntityLink) and r.origin == ORIGIN_TEXT]
        )
        user_ids = set(names.text_authors.values())
        for row in rows:
            user_ids.update(_people_of(row))
        names.logins = await _listable_logins(session, reader, user_ids)
        names.hidden = user_ids - names.logins.keys()
        names.keys = await _key_labels(session, reader, {r.created_via_api_key_id for r in rows})
        names.clients = await _lookup(
            session, AgentSession.id, AgentSession.client_name, {r.created_agent_session_id for r in rows}
        )
        return names

    def login(self, user_id: int | None) -> str | None:
        """The login of *user_id*, :data:`HIDDEN_PERSON` for one the reader may not list, None for nobody."""
        if user_id is None:
            return None
        return HIDDEN_PERSON if user_id in self.hidden else self.logins.get(user_id)

    def text_author(self, row: Any) -> str | None:
        if not isinstance(row, EntityLink):
            return None
        return self.login(self.text_authors.get(row.id))

    def agent(self, key_id: int | None, session_id: int | None) -> dict[str, str] | None:
        out: dict[str, str] = {}
        client = self.clients.get(session_id) if session_id is not None else None
        if client:
            out["client"] = client
        key = self.keys.get(key_id) if key_id is not None else None
        if key:
            out["key"] = key
        return out or None


# ---------------------------------------------------------------------------
# Filters (``filter={"origin": [...], "confirmed": ...}``)
# ---------------------------------------------------------------------------


def matches_confirmed(shape: dict[str, Any] | None, wanted: str | bool, *, for_person: bool = False) -> bool:
    """Whether an edge's provenance passes ``confirmed``.

    ``True`` or ``"any"``: explicit or accepted by anyone (a person, an agent,
    or before provenance was recorded). ``"agent_for_user"``: explicit, or
    accepted by a person, or by an agent on behalf of a person (*for_person*:
    the row names that person, whether or not this reader is shown them; also
    a pre-provenance accept). ``"person"``: explicit or accepted by a person in
    a signed-in session. ``False``: only edges still waiting for a decision
    (``unconfirmed``). Explicit means made on purpose (by a person, an agent,
    a text, an import) and needs no confirmation. An edge read live without a
    row (parent, a hub, a file) counts as explicit.
    """
    state = provenance.CONFIRMATION_EXPLICIT if shape is None else shape["confirmation"]
    if wanted is False:
        return state == provenance.CONFIRMATION_UNCONFIRMED
    if wanted is True or wanted == CONFIRMED_ANY:
        return state not in _NOT_CONFIRMED
    if wanted == CONFIRMED_PERSON:
        return state in _CONFIRMED_BY_A_PERSON
    if state == provenance.CONFIRMATION_AGENT_CONFIRMED:
        return for_person
    return state not in _NOT_CONFIRMED


CONFIRMED_NONE = "unconfirmed"


def confirmed_filter_value(value: Any) -> str:
    """The one value of ``filter["confirmed"]``: ``any`` (also ``true``), ``person``, ``agent_for_user`` or
    ``unconfirmed`` (also ``false``); raise ValueError otherwise."""
    if value is True:
        return CONFIRMED_ANY
    if value is False:
        return CONFIRMED_NONE
    text = value.strip().lower() if isinstance(value, str) else None
    if text not in (*CONFIRMED_VALUES, CONFIRMED_NONE):
        raise ValueError(
            'filter["confirmed"] is true, false, "person" (confirmed by a person), "agent_for_user" (also by an '
            'agent on behalf of a person) or "any"'
        )
    return text


def check_origins(values: Iterable[str]) -> None:
    """Raise ValueError naming the values of ``filter["origin"]`` that are not origins."""
    unknown = sorted(set(values) - set(ORIGINS))
    if unknown:
        raise ValueError(f"Unknown origin(s) in filter: {', '.join(unknown)}. Use {', '.join(ORIGINS)}")


def filter_edges(graph: LinkGraph, *, origins: Iterable[str] | None, confirmed: str | None) -> None:
    """Keep the edges of *graph* whose provenance matches ``origin`` and ``confirmed``, and what they still join.

    With a root, only what stays connected to it through kept edges is kept:
    a node whose link to the root was dropped goes, with the edges behind it.
    """
    wanted: str | bool | None = False if confirmed == CONFIRMED_NONE else confirmed
    kept_origins = None if origins is None else set(origins)
    graph.edges = [edge for edge in graph.edges if _edge_kept(edge, kept_origins, wanted)]
    joined = _joined(graph)
    graph.edges = [edge for edge in graph.edges if edge.source in joined and edge.target in joined]
    graph.nodes = [node for node in graph.nodes if node.ref in joined]


def _joined(graph: LinkGraph) -> set[str]:
    """What the edges of *graph* still join: to its root when it has one, else any end."""
    if graph.root is not None:
        return _reachable(graph.root.ref, graph.edges)
    return {end for edge in graph.edges for end in (edge.source, edge.target)}


def _reachable(root: str, edges: Iterable[LinkEdge]) -> set[str]:
    """The refs connected to *root* through *edges*, either way."""
    neighbours: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        neighbours[edge.source].add(edge.target)
        neighbours[edge.target].add(edge.source)
    seen = {root}
    todo = [root]
    while todo:
        for ref in neighbours[todo.pop()] - seen:
            seen.add(ref)
            todo.append(ref)
    return seen


def _edge_kept(edge: LinkEdge, origins: set[str] | None, wanted: str | bool | None) -> bool:
    if origins is not None and not matches_origin(edge.provenance, origins):
        return False
    return wanted is None or matches_confirmed(edge.provenance, wanted, for_person=edge.confirmed_for_person)


def matches_origin(shape: dict[str, Any] | None, origins: Iterable[str]) -> bool:
    """Whether an edge's origin is one of *origins*; an edge read live without a row has none and never matches."""
    return shape is not None and shape["origin"] in set(origins)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

#: Origins whose note says nothing a reader needs: a person's own act, a text someone wrote, an import, the unknown.
_QUIET_ORIGINS = frozenset({ORIGIN_PERSON, ORIGIN_TEXT, ORIGIN_IMPORT, ORIGIN_UNKNOWN})


def note(shape: dict[str, Any] | None, label: str | None = None, *, agents: bool = True) -> str:
    """The marker after an edge in compact text: ``{rule:glossary}``, ``{llm 0.72 unconfirmed}``, ``{agent for alex}``.

    Empty for an edge without provenance, and for a person's link, a text
    link, an import or an unknown row. *label* is the edge's label (a
    mention's confidence). *agents* False leaves out the note of an agent's
    own link (explicit too), for lines that mark only what is not explicit.
    """
    if shape is None or shape["origin"] in _QUIET_ORIGINS:
        return ""
    if shape["origin"] == ORIGIN_AGENT:
        return _agent_note(shape) if agents else ""
    return "{" + " ".join(_note_parts(shape, label)) + "}"


def _note_parts(shape: dict[str, Any], label: str | None) -> list[str]:
    origin = shape["origin"]
    if origin == ORIGIN_RULE:
        parts = [f"rule:{shape['detail']}" if shape.get("detail") else origin]
        unconfirmed = shape["confirmation"] == provenance.CONFIRMATION_UNCONFIRMED
        return parts if unconfirmed else [*parts, shape["confirmation"]]
    parts = [origin, label] if origin == ORIGIN_LLM and label else [origin]
    return [*parts, shape["confirmation"]]


def _agent_note(shape: dict[str, Any]) -> str:
    if shape.get("autonomous"):
        return "{agent autonomous}"
    person = shape.get("on_behalf_of")
    return f"{{agent for {person}}}" if person else "{agent}"


def describe_label(shape: dict[str, Any] | None) -> str | None:
    """A sentence for people: "added by claude-code on behalf of alex", "LLM, started by priya, not confirmed"."""
    if shape is None:
        return None
    return _LABELS.get(shape["origin"], _unknown_label)(shape)


def recorded_label(shape: dict[str, Any] | None) -> str | None:
    """Who made a record, for "Recorded by ...": "alex", "claude-code on behalf of alex", "build-bot (autonomous)".

    None when nothing may be said: no shape, the anonymous reader (shown no
    people), or an origin that names nobody. A user the reader's directory
    hides is "a person" ("claude-code on behalf of a person").
    """
    if shape is None:
        return None
    if shape["origin"] == ORIGIN_AGENT:
        return _agent_name(shape) + _acting_suffix(shape)
    if shape["origin"] == ORIGIN_PERSON:
        return person_name(shape.get("by"))
    return None


def _text_label(_shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    return _("written in the text")


def _import_label(_shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    return _("imported")


def _unknown_label(_shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    return _("origin unknown")


def _person_label(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    by = shape.get("by")
    return _("added by %(name)s") % {"name": by} if by and by != HIDDEN_PERSON else _("added by a person")


def _agent_label(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    return _("added by %(agent)s") % {"agent": _agent_name(shape)} + _acting_suffix(shape)


def _similarity_label(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    return _("suggested by similarity") + _confirmation_suffix(shape)


def _rule_label(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    detail = shape.get("detail") or ""
    return (_("by rule: %(rule)s") % {"rule": detail} if detail else _("by a rule")) + _confirmation_suffix(shape)


def _llm_label(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    return _("LLM") + _started_by(shape) + _confirmation_suffix(shape)


_LABELS = {
    ORIGIN_TEXT: _text_label,
    ORIGIN_IMPORT: _import_label,
    ORIGIN_UNKNOWN: _unknown_label,
    ORIGIN_PERSON: _person_label,
    ORIGIN_AGENT: _agent_label,
    ORIGIN_SIMILARITY: _similarity_label,
    ORIGIN_RULE: _rule_label,
    ORIGIN_LLM: _llm_label,
}


def person_name(login: str | None) -> str | None:
    """*login* for text: :data:`HIDDEN_PERSON` in the reader's language, anything else unchanged."""
    from specivo.core.i18n import gettext as _

    return _("a person") if login == HIDDEN_PERSON else login


def _agent_name(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    agent = shape.get("agent") or {}
    by = shape.get("by")
    # The agent's own account hidden from the reader is "an agent", not "a person".
    return agent.get("client") or agent.get("key") or (by if by != HIDDEN_PERSON else None) or _("an agent")


def _acting_suffix(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    if shape.get("autonomous"):
        return " " + _("(autonomous)")
    person = shape.get("on_behalf_of")
    if person == UNKNOWN_PERSON:
        return ", " + _("on behalf of: unknown")
    return " " + _("on behalf of %(name)s") % {"name": person_name(person)} if person else ""


def _started_by(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    if shape.get("autonomous"):
        return " " + _("(autonomous)")
    person = shape.get("on_behalf_of")
    if person and person != UNKNOWN_PERSON:
        return ", " + _("started by %(name)s") % {"name": person_name(person)}
    return ""


def _confirmation_suffix(shape: dict[str, Any]) -> str:
    from specivo.core.i18n import gettext as _

    state = shape["confirmation"]
    who = shape.get("confirmed_by")
    if state == provenance.CONFIRMATION_UNCONFIRMED:
        return ", " + _("not confirmed")
    if state == provenance.CONFIRMATION_REJECTED:
        rejected_by = shape.get("rejected_by")
        if rejected_by:
            return ", " + _("rejected by %(name)s") % {"name": person_name(rejected_by)}
        return ", " + _("rejected")
    if state == provenance.CONFIRMATION_AGENT_CONFIRMED:
        person = shape.get("confirmed_on_behalf_of")
        # Through a person's own key the agent is the person's: name the agent, not the person twice.
        agent = who if who and who != person and who != HIDDEN_PERSON else _("an agent")
        text = ", " + _("accepted by %(name)s") % {"name": agent}
        return text + (" " + _("on behalf of %(name)s") % {"name": person_name(person)} if person else "")
    if who:
        return ", " + _("accepted by %(name)s") % {"name": person_name(who)}
    return ", " + _("accepted")
