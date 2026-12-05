"""The group of each timeline tree, for the grouping asked: version, parent, assignee or none.

:func:`grouper` loads what a grouping names in one or two queries and returns
the ``group_of`` callback :func:`specivo.services.timeline_layout.arrange`
takes. What a group shows is only what the reader may see:

- **version**: a version of a project where the reader holds ``view_issues``
  (a shared version of another project is no group: its rows are under
  ``none``);
- **assignee**: a person among those the reader may list
  (``visible_users_clause``); anyone else is ``other``, unassigned ``none``;
- **parent**: the top row's parent when the reader may see it, else the top
  row itself when it has child rows, else ``none``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.calendar_access import readable_project_ids
from specivo.services.permission_service import visible_users_clause
from specivo.services.timeline_layout import (
    GROUP_ASSIGNEE,
    GROUP_PARENT,
    GROUP_VERSION,
    Group,
    all_group,
    issue_group,
    none_group,
    other_group,
    person_group,
    version_group,
)

GroupOf = Callable[[int, bool, int], Group]


@dataclass(frozen=True, slots=True)
class Named:
    """An issue the reader may see: its ref and title."""

    ref: str
    title: str


@dataclass(frozen=True, slots=True)
class GroupFacts:
    """What grouping reads of the rows, by row id."""

    rows: Mapping[int, Named]
    version_of: Mapping[int, int | None]
    assignee_of: Mapping[int, int | None]
    #: The parent of a row, when the reader may see it.
    parent_of: Mapping[int, Named]


async def grouper(session: AsyncSession, reader: User, grouping: str, facts: GroupFacts) -> GroupOf:
    """The ``group_of(top, has_children, index)`` of *grouping* (``none`` for an unknown one)."""
    build = _BUILDERS.get(grouping)
    if build is None:
        return lambda _top, _has_children, _index: all_group()
    return await build(session, reader, facts)


async def _by_version(session: AsyncSession, reader: User, facts: GroupFacts) -> GroupOf:
    wanted = sorted({v for v in facts.version_of.values() if v is not None})
    groups: dict[int, Group] = {}
    if wanted:
        rows = (
            await session.execute(
                select(Version.id, Version.name, Version.effective_date, Version.project_id).where(
                    Version.id.in_(wanted)
                )
            )
        ).all()
        readable = await readable_project_ids(session, reader, {row.project_id for row in rows})
        groups = {
            row.id: version_group(row.id, row.name, row.effective_date) for row in rows if row.project_id in readable
        }

    def group_of(top: int, _has_children: bool, _index: int) -> Group:
        version_id = facts.version_of.get(top)
        return groups.get(version_id, none_group()) if version_id is not None else none_group()

    return group_of


async def _by_assignee(session: AsyncSession, reader: User, facts: GroupFacts) -> GroupOf:
    wanted = sorted({a for a in facts.assignee_of.values() if a is not None})
    groups: dict[int, Group] = {}
    if wanted:
        stmt = select(User.id, User.login, User.display_name).where(User.id.in_(wanted))
        visible = await visible_users_clause(session, reader)
        if visible is not None:
            stmt = stmt.where(visible)
        groups = {
            row.id: person_group(row.login, row.display_name or row.login, row.id)
            for row in (await session.execute(stmt)).all()
        }

    def group_of(top: int, _has_children: bool, _index: int) -> Group:
        assignee = facts.assignee_of.get(top)
        if assignee is None:
            return none_group()
        return groups.get(assignee, other_group())

    return group_of


async def _by_parent(_session: AsyncSession, _reader: User, facts: GroupFacts) -> GroupOf:
    first_seen: dict[str, int] = {}

    def group_of(top: int, has_children: bool, index: int) -> Group:
        named = facts.parent_of.get(top) or (facts.rows[top] if has_children else None)
        if named is None:
            return none_group()
        return issue_group(named.ref, named.title, first_seen.setdefault(named.ref, index))

    return group_of


_BUILDERS: dict[str, Callable[[AsyncSession, User, GroupFacts], Awaitable[GroupOf]]] = {
    GROUP_VERSION: _by_version,
    GROUP_ASSIGNEE: _by_assignee,
    GROUP_PARENT: _by_parent,
}
