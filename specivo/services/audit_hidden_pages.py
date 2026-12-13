"""Audit rows that name a wiki page in a project whose wiki the reader may not read.

Typed link events (``typed_link_added`` / ``typed_link_removed``) and link
suggestion decisions (``link_suggestion_accepted`` / ``_dismissed``) store
both ends' refs in ``details`` (``ref``, ``other_ref``), and a page end is
``wiki:KEY/slug``. A reader of an agent session's steps (the session page,
its REST twin, the timeline and the figures, all through
``agent_work_session_reads.hidden_steps_clause``) must not learn of a page
in another project whose wiki it may not read. The rule is applied when the
rows are read, so rows written before it are covered too.

A row is left out when any string of its ``details`` is a wiki ref whose
project key names an existing project in which the reader lacks
``view_wiki_pages`` or whose wiki module is off (``projects_granting(...,
module=True)``, the rule of the link graph's page nodes). A key that names
no project names nothing (the page cannot be found through it).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Text, cast, exists, func, literal, literal_column, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH

from specivo.models.project import Project
from specivo.models.security_audit import SecurityAuditLog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

#: Every string of the details that starts like a wiki ref (any case).
_WIKI_STRINGS = '$.** ? (@.type() == "string" && @ like_regex "^wiki:" flag "i")'
#: The project key of a wiki ref, upper-cased first.
_WIKI_REF_RE = "^WIKI:([A-Z][A-Z0-9_]*)/"


async def hidden_wiki_keys(session: AsyncSession, viewer: User) -> list[str]:
    """The keys (upper case) of the projects whose wiki *viewer* may not read."""
    from specivo.services.permission_service import Permission, projects_granting

    projects = list((await session.execute(select(Project))).scalars())
    readable = await projects_granting(session, viewer, projects, Permission.VIEW_WIKI, module=True)
    return sorted({project.key.upper() for project in projects if project.id not in readable})


def names_wiki_of_clause(keys: list[str]) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: a string of the row's details is a wiki ref into one of *keys*."""
    strings = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_WIKI_STRINGS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("detail_wiki_refs")
    )
    project_key = func.regexp_match(
        func.upper(strings.c.value.op("#>>")(literal_column("'{}'::text[]"))), _WIKI_REF_RE, type_=ARRAY(Text)
    )[1]
    return exists(select(literal(1)).select_from(strings).where(project_key.in_(keys)))


async def hidden_pages_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """A predicate keeping the rows that name no wiki page hidden from *viewer*; None when every wiki is readable."""
    from sqlalchemy import not_

    keys = await hidden_wiki_keys(session, viewer)
    return not_(names_wiki_of_clause(keys)) if keys else None
