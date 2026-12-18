"""Audit rows that name a wiki page in a project whose wiki the reader may not read.

Typed link events (``typed_link_added`` / ``typed_link_removed``) and link
suggestion decisions (``link_suggestion_accepted`` / ``_dismissed``) store
both ends' refs in ``details`` (``ref``, ``other_ref``), and a page end is
``wiki:KEY/slug``. A reader of an agent session's steps (the session page,
its REST twin, the timeline and the figures, all through
``agent_work_session_reads.hidden_steps_clause``) must not learn of a page
in another project whose wiki it may not read. The rule is applied when the
rows are read, so rows written before it are covered too.

A row is left out when it names a page of a project whose wiki the reader
may not read (no ``view_wiki``, or the wiki module off;
``projects_granting(..., module=True)``, the rule of the link graph's page
nodes). One predicate, :func:`names_wiki_of_clause`, holds the shapes the
audit writers are known to name a page in (a writer with a new shape is
added there, not at its call site):

- a wiki ref in any string of its ``details``, read with the ref grammar's
  own leniency (``parse_item_ref``: any space ``str.strip`` removes, around
  the scheme, the colon, the key and the slash; any case), so rows written
  from raw input are covered;
- an object in its ``details`` that is a page by id (``{"kind": "wiki_page",
  "project_id": ...}``, the dropped passage links);
- a page row filed under the page's project: a wiki event (``wiki_*``: wiki
  pages, REST routes, MCP wiki tools, ``{"project_key", "slug", ...}``), a
  row with ``details.wiki_slug`` (page tags), an attachment row on a page
  (``details.container_type = 'WikiPage'``), or an ``api_request`` row of a
  wiki route (``/wiki/`` inside it, or ``/wiki`` at its end); its project
  is its ``project_id``, ``details.project_key`` or
  ``details.params.project_key`` (trimmed, any case).

Every shape but the wiki events has ``wiki`` in its details' text, so the
details are walked (one ``jsonb_path_query`` pass for refs and page
objects) only for the rows whose text has it; the hidden wikis are read
once per database session and reader (:func:`hidden_wikis`).

New rows name a page in the canonical form (``entity_link_refs.canonical_ref``
in the MCP link and tag tools), with the project's id where it is known; the
lenient reading is for the rows written before.

Old rows name a project by its key at the time, so the keys of such a
project include its retired keys (``project_key_aliases``). A retired key
that is now another, readable project's key is hidden too (fail closed:
the rename time is not compared with the row's). A key that names no
project, current or retired, names nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import Text, and_, cast, exists, false, func, literal, literal_column, not_, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH

from specivo.core.sql_ids import id_in
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

#: Any character ``str.strip`` removes: PostgreSQL's ``\s`` leaves out NBSP and the other Unicode spaces.
_SPACE = r"[\s\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\u001c-\u001f]"
#: The details' strings that may be wiki refs (``wiki`` in them, any case) and their page objects, in one walk.
_WIKI_VALUES = '$.** ? ((@.type() == "string" && @ like_regex "wiki" flag "i") || @.kind == "wiki_page")'
#: The project key of a wiki ref, upper-cased first; the space ``parse_item_ref`` strips is allowed.
_WIKI_REF_RE = rf"^{_SPACE}*WIKI{_SPACE}*:{_SPACE}*([A-Z][A-Z0-9_]*){_SPACE}*/"
#: Space at either end of a project key.
_EDGE_SPACE_RE = rf"^{_SPACE}+|{_SPACE}+$"
#: Where :func:`hidden_wikis` keeps its answers for the session (``session.info``), by reader.
_CACHE_KEY = "audit_hidden_wikis"


#: The audit events of wiki pages: their rows name the page by ``project_id`` / ``details.project_key``.
WIKI_EVENTS = tuple(
    str(event)
    for event in (
        AuditEvent.WIKI_READ,
        AuditEvent.WIKI_UPDATED,
        AuditEvent.WIKI_LISTED,
        AuditEvent.WIKI_CREATED,
        AuditEvent.WIKI_DELETED,
        AuditEvent.WIKI_RESTORED,
    )
)


@dataclass(frozen=True, slots=True)
class HiddenWikis:
    """The projects whose wiki a reader may not read: their ids, and their keys (current and retired, upper case)."""

    ids: list[int]
    keys: list[str]


async def hidden_wikis(session: AsyncSession, viewer: User) -> HiddenWikis:
    """The projects whose wiki *viewer* may not read; read once per database session (a request) and reader."""
    cache: dict[int, HiddenWikis] = session.info.setdefault(_CACHE_KEY, {})
    if viewer.id not in cache:
        cache[viewer.id] = await _read_hidden_wikis(session, viewer)
    return cache[viewer.id]


async def _read_hidden_wikis(session: AsyncSession, viewer: User) -> HiddenWikis:
    from specivo.services.permission_service import Permission, projects_granting

    projects = list((await session.execute(select(Project))).scalars())
    readable = await projects_granting(session, viewer, projects, Permission.VIEW_WIKI, module=True)
    hidden = {project.id: project.key for project in projects if project.id not in readable}
    retired = (
        (await session.execute(select(ProjectKeyAlias.old_key).where(id_in(ProjectKeyAlias.project_id, hidden))))
        .scalars()
        .all()
        if hidden
        else []
    )
    return HiddenWikis(sorted(hidden), sorted({key.upper() for key in (*hidden.values(), *retired)}))


def names_wiki_of_clause(hidden: HiddenWikis) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names a page of one of the *hidden* wikis (module docstring)."""
    wiki_event = and_(SecurityAuditLog.event_type.in_(WIKI_EVENTS), _row_project_hidden(hidden))
    walked = or_(_by_value(hidden), and_(_is_page_row(), _row_project_hidden(hidden)))
    # A cheap test first: every other shape has "wiki" in the details' text.
    return or_(wiki_event, and_(cast(SecurityAuditLog.details, Text).ilike("%wiki%"), walked))


def _text(value: ColumnElement[Any]) -> ColumnElement[str]:
    """A jsonb scalar as text (a string without its quotes)."""
    return value.op("#>>", return_type=Text)(literal_column("'{}'::text[]"))


def _key(text: ColumnElement[str]) -> ColumnElement[str]:
    """A project key as written: trimmed of any space (``str.strip``), upper case."""
    return func.upper(func.regexp_replace(text, _EDGE_SPACE_RE, "", "g"))


def _by_value(hidden: HiddenWikis) -> ColumnElement[bool]:
    """A wiki ref string or a page object of the details names a hidden wiki."""
    values = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_WIKI_VALUES), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("detail_wiki_values")
    )
    value = values.c.value
    is_string = func.jsonb_typeof(value) == "string"
    ref_key = func.regexp_match(func.upper(_text(value)), _WIKI_REF_RE, type_=ARRAY(Text))[1]
    page_project = value.op("->>", return_type=Text)(literal_column("'project_id'"))
    ids = [str(project_id) for project_id in hidden.ids]
    named = or_(and_(is_string, ref_key.in_(hidden.keys)), and_(not_(is_string), page_project.in_(ids)))
    return exists(select(literal(1)).select_from(values).where(named))


def _is_page_row() -> ColumnElement[bool]:
    """A row about one wiki page (or a project's wiki), other than a wiki event: its project names the wiki."""
    details = SecurityAuditLog.details
    route = details.op("->>", return_type=Text)(literal_column("'route'"))
    container = details.op("->>", return_type=Text)(literal_column("'container_type'"))
    return or_(
        details.op("?", is_comparison=True)(literal_column("'wiki_slug'")),
        container == "WikiPage",
        and_(
            SecurityAuditLog.event_type == str(AuditEvent.API_REQUEST),
            or_(route.like("%/wiki/%"), route.like("%/wiki")),
        ),
    )


def _row_project_hidden(hidden: HiddenWikis) -> ColumnElement[bool]:
    details = SecurityAuditLog.details
    named = details.op("->>", return_type=Text)(literal_column("'project_key'"))
    param = details.op("#>>", return_type=Text)(literal_column("'{params,project_key}'::text[]"))
    return or_(
        func.coalesce(id_in(SecurityAuditLog.project_id, hidden.ids), false()),
        func.coalesce(_key(named).in_(hidden.keys), false()),
        func.coalesce(_key(param).in_(hidden.keys), false()),
    )


async def hidden_pages_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """A predicate keeping the rows that name no wiki page hidden from *viewer*; None when every wiki is readable."""
    hidden = await hidden_wikis(session, viewer)
    return not_(names_wiki_of_clause(hidden)) if hidden.keys else None
