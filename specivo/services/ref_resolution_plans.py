"""The plan refs of :func:`~specivo.services.ref_resolution.resolve_refs`: versions, sprints, recurring patterns.

The refs (:mod:`specivo.services.plan_refs`) and who may open each:

- ``version:ACME/<name>`` and ``sprint:ACME/<name>``: the version or sprint of
  that project with that name (the oldest when several share it, as the link
  graph's ``get_links`` root); failing that, a name of digits is read as the
  id of a version or sprint of that project. The reader holds ``view_issues``
  in the project with the issue tracking module on
  (``calendar_access.readable_project_ids``): the rule the agenda lists them
  by and the link graph's hubs are read by.
- ``pattern:ACME/<id>``: the pattern with that id in that project, under the
  same project rule and the pattern list's own read rule
  (``pattern_visibility.visible_in_projects_clause``): a private pattern only
  for readers who would see its private issues, an agent bound by its person.

As for every type, the answer for a hidden one is the answer for a missing
one, and each type costs the same statements for any batch: the project rule
is decided over the reader's own and the public projects (never over the
asked ids), a key that names no project asks under no project id, and the rows
are read in one statement whatever is granted.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import false, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.entity_link_refs import ItemRef, as_row_id
from specivo.services.plan_refs import PATTERN_REF, SPRINT_REF, VERSION_REF
from specivo.services.project_keys import KeyedProject
from specivo.services.ref_resolution import _NO_PROJECT, _Found, _Resolver


def _asked(refs: list[ItemRef], keys: dict[str, KeyedProject]) -> dict[ItemRef, KeyedProject]:
    """The project each ref names (``_NO_PROJECT`` for a key that names none)."""
    return {ref: keys.get(str(ref.project_key), _NO_PROJECT) for ref in refs}


async def _granted(session: AsyncSession, reader: User, keys: dict[str, KeyedProject]) -> set[int]:
    """The projects of the batch where *reader* holds ``view_issues`` with issue tracking on.

    As for decisions (``decision_access.readable_among``): a non-administrator
    is checked over their own and the public projects, never over the asked
    ids, so a hidden project costs what a key that names none does.
    """
    from specivo.services.api_key_scope import acts_as_admin
    from specivo.services.calendar_access import readable_project_ids
    from specivo.services.decision_access import candidate_projects

    wanted = {project.id for project in keys.values()}
    candidates = wanted if acts_as_admin(reader) else {p.id for p in await candidate_projects(session, reader)}
    return await readable_project_ids(session, reader, candidates) & wanted


async def _named(
    session: AsyncSession,
    reader: User,
    refs: list[ItemRef],
    keys: dict[str, KeyedProject],
    model: type[Version] | type[Sprint],
    url: Callable[[str, int], str],
) -> dict[ItemRef, _Found]:
    """Versions or sprints (*model*) by project and name, else by project and id; one statement."""
    asked = _asked(refs, keys)
    granted = await _granted(session, reader, keys)
    names = sorted({str(ref.key) for ref in refs})
    ids = sorted({row_id for name in names if (row_id := as_row_id(name)) is not None})
    project_ids = sorted({project.id for project in asked.values()})
    rows = await session.execute(
        select(model.id, model.project_id, model.name, model.updated_at)
        .where(
            id_in(model.project_id, project_ids), or_(model.name.in_(names), id_in(model.id, ids) if ids else false())
        )
        .order_by(model.id)
    )
    by_name: dict[tuple[int, str], tuple[int, datetime]] = {}
    by_id: dict[tuple[int, int], tuple[int, datetime]] = {}
    for row_id, project_id, name, updated_at in rows:
        by_name.setdefault((project_id, name), (row_id, updated_at))
        by_id[(project_id, row_id)] = (row_id, updated_at)
    out: dict[ItemRef, _Found] = {}
    for ref, project in asked.items():
        row_id = as_row_id(str(ref.key))
        match = by_name.get((project.id, str(ref.key))) or (by_id.get((project.id, row_id)) if row_id else None)
        if match is not None and project.id in granted:
            found_id, updated_at = match
            current = ItemRef(ref.type, project.key, ref.key)
            out[ref] = _Found(current, url(project.key, found_id), updated_at, found_id, project.id)
    return out


async def resolve_versions(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """``version:KEY/<name or id>``; see the module docstring."""
    from specivo.services.calendar_plans import version_url

    return await _named(session, reader, refs, keys, Version, version_url)


async def resolve_sprints(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """``sprint:KEY/<name or id>``; see the module docstring."""
    from specivo.services.calendar_plans import sprint_url

    return await _named(session, reader, refs, keys, Sprint, sprint_url)


async def resolve_patterns(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """``pattern:KEY/<id>``: that project's pattern, by the pattern list's rule; one statement for the rows."""
    from specivo.services.calendar_recurring import pattern_url
    from specivo.services.pattern_visibility import visible_in_projects_clause

    asked = _asked(refs, keys)
    granted = await _granted(session, reader, keys)
    projects = (await session.scalars(select(Project).where(id_in(Project.id, sorted(granted))))).all()
    clause = await visible_in_projects_clause(session, reader, projects)
    pairs = sorted({(project.id, int(ref.key)) for ref, project in asked.items()})
    rows = await session.execute(
        select(RecurringPattern.project_id, RecurringPattern.id, RecurringPattern.updated_at).where(
            tuple_(RecurringPattern.project_id, RecurringPattern.id).in_(pairs), clause
        )
    )
    found = {(project_id, pattern_id): updated_at for project_id, pattern_id, updated_at in rows}
    return {
        ref: _Found(
            ItemRef(PATTERN_REF, project.key, int(ref.key)),
            pattern_url(project.key, int(ref.key)),
            found[(project.id, int(ref.key))],
            int(ref.key),
            project.id,
        )
        for ref, project in asked.items()
        if project.id in granted and (project.id, int(ref.key)) in found
    }


#: The plan types and the statement that reads each for a batch (``ref_resolution._RESOLVERS``).
PLAN_RESOLVERS: dict[str, _Resolver] = {
    VERSION_REF: resolve_versions,
    SPRINT_REF: resolve_sprints,
    PATTERN_REF: resolve_patterns,
}
