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
nodes) in either shape:

- any string of its ``details`` is a wiki ref (``wiki:KEY/slug``, any case)
  into such a project;
- it is a wiki event (``wiki_read``, ``wiki_updated``, ``wiki_listed``,
  ``wiki_created``, ``wiki_deleted``, ``wiki_restored``: the rows of the wiki
  pages, REST routes and MCP wiki tools, ``{"project_key", "slug", ...}``)
  whose ``project_id`` or trimmed ``details.project_key`` is such a project.

Old rows name a project by its key at the time, so the keys of such a
project include its retired keys (``project_key_aliases``). A retired key
that is now another, readable project's key is hidden too (fail closed:
the rename time is not compared with the row's). A key that names no
project, current or retired, names nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import Text, and_, cast, exists, false, func, literal, literal_column, not_, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH

from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

#: Every string of the details that starts like a wiki ref (any case).
_WIKI_STRINGS = '$.** ? (@.type() == "string" && @ like_regex "^wiki:" flag "i")'
#: The project key of a wiki ref, upper-cased first.
_WIKI_REF_RE = "^WIKI:([A-Z][A-Z0-9_]*)/"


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
    """The projects whose wiki *viewer* may not read."""
    from specivo.services.permission_service import Permission, projects_granting

    projects = list((await session.execute(select(Project))).scalars())
    readable = await projects_granting(session, viewer, projects, Permission.VIEW_WIKI, module=True)
    hidden = {project.id: project.key for project in projects if project.id not in readable}
    retired = (
        (await session.execute(select(ProjectKeyAlias.old_key).where(ProjectKeyAlias.project_id.in_(hidden))))
        .scalars()
        .all()
        if hidden
        else []
    )
    return HiddenWikis(sorted(hidden), sorted({key.upper() for key in (*hidden.values(), *retired)}))


def names_wiki_of_clause(hidden: HiddenWikis) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names a page of one of the *hidden* wikis (module docstring)."""
    strings = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_WIKI_STRINGS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("detail_wiki_refs")
    )
    ref_key = func.regexp_match(
        func.upper(strings.c.value.op("#>>")(literal_column("'{}'::text[]"))), _WIKI_REF_RE, type_=ARRAY(Text)
    )[1]
    by_ref = exists(select(literal(1)).select_from(strings).where(ref_key.in_(hidden.keys)))
    detail_key = func.upper(
        func.btrim(SecurityAuditLog.details.op("->>", return_type=Text)(literal_column("'project_key'")))
    )
    by_wiki_event = and_(
        SecurityAuditLog.event_type.in_(WIKI_EVENTS),
        or_(
            func.coalesce(SecurityAuditLog.project_id.in_(hidden.ids), false()),
            func.coalesce(detail_key.in_(hidden.keys), false()),
        ),
    )
    return or_(by_ref, by_wiki_event)


async def hidden_pages_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """A predicate keeping the rows that name no wiki page hidden from *viewer*; None when every wiki is readable."""
    hidden = await hidden_wikis(session, viewer)
    return not_(names_wiki_of_clause(hidden)) if hidden.keys else None
