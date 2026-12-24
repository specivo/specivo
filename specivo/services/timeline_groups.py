"""What a timeline row may name (its assignee, its version) and the group of each timeline tree.

:func:`row_people` and :func:`row_versions` load, in one or two queries
each, the people and versions the rows name that the reader may see; the
rows show them (``assignee``, ``version``) and :func:`grouper` groups by
them, so both follow one rule:

- **version**: a version of a project where the reader holds ``view_issues``
  (a shared version of another project is not named: the row's ``version``
  is null and it is grouped under ``none``);
- **assignee**: a person among those the reader may list
  (``visible_users_clause``); anyone else is not named (``assignee`` null)
  and grouped as ``other``, unassigned ``none``;
- **parent**: the top row's parent when the reader may see it, else the top
  row itself when it has child rows, else ``none``.

:func:`grouper` returns the ``group_of`` callback
:func:`specivo.services.timeline_layout.arrange` takes; it reads no more.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.calendar_access import readable_project_ids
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
from specivo.services.user_listing import visible_users_clause

GroupOf = Callable[[int, bool, int], Group]


@dataclass(frozen=True, slots=True)
class Named:
    """An issue the reader may see: its ref and title."""

    ref: str
    title: str


@dataclass(frozen=True, slots=True)
class Person:
    """An assignee the reader may list."""

    id: int
    login: str
    name: str

    def as_dict(self) -> dict[str, str]:
        """The person as JSON (``TimelinePersonOut``)."""
        return {"login": self.login, "name": self.name}


@dataclass(frozen=True, slots=True)
class VersionName:
    """A version of a project where the reader holds ``view_issues``."""

    id: int
    name: str
    on: date | None

    def as_dict(self) -> dict[str, int | str]:
        """The version as JSON (``TimelineVersionOut``)."""
        return {"id": self.id, "name": self.name}


@dataclass(frozen=True, slots=True)
class GroupFacts:
    """What grouping reads of the rows, by row id."""

    rows: Mapping[int, Named]
    version_of: Mapping[int, int | None]
    assignee_of: Mapping[int, int | None]
    #: The parent of a row, when the reader may see it.
    parent_of: Mapping[int, Named]
    #: The people and versions the reader may see, by id (:func:`row_people`, :func:`row_versions`).
    people: Mapping[int, Person] = field(default_factory=dict)
    versions: Mapping[int, VersionName] = field(default_factory=dict)


async def row_people(session: AsyncSession, reader: User, ids: Iterable[int | None]) -> dict[int, Person]:
    """The people among *ids* that *reader* may list, by id; one query (none for no ids)."""
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    stmt = select(User.id, User.login, User.display_name).where(id_in(User.id, wanted))
    visible = await visible_users_clause(session, reader)
    if visible is not None:
        stmt = stmt.where(visible)
    return {
        row.id: Person(row.id, row.login, row.display_name or row.login) for row in (await session.execute(stmt)).all()
    }


async def row_versions(session: AsyncSession, reader: User, ids: Iterable[int | None]) -> dict[int, VersionName]:
    """The versions among *ids* of projects where *reader* holds ``view_issues``, by id."""
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    stmt = select(Version.id, Version.name, Version.effective_date, Version.project_id).where(id_in(Version.id, wanted))
    rows = (await session.execute(stmt)).all()
    readable = await readable_project_ids(session, reader, {row.project_id for row in rows})
    return {row.id: VersionName(row.id, row.name, row.effective_date) for row in rows if row.project_id in readable}


def grouper(grouping: str, facts: GroupFacts) -> GroupOf:
    """The ``group_of(top, has_children, index)`` of *grouping* (``none`` for an unknown one)."""
    build = _BUILDERS.get(grouping)
    if build is None:
        return lambda _top, _has_children, _index: all_group()
    return build(facts)


def _by_version(facts: GroupFacts) -> GroupOf:
    groups = {v.id: version_group(v.id, v.name, v.on) for v in facts.versions.values()}

    def group_of(top: int, _has_children: bool, _index: int) -> Group:
        version_id = facts.version_of.get(top)
        return groups.get(version_id, none_group()) if version_id is not None else none_group()

    return group_of


def _by_assignee(facts: GroupFacts) -> GroupOf:
    groups = {p.id: person_group(p.login, p.name, p.id) for p in facts.people.values()}

    def group_of(top: int, _has_children: bool, _index: int) -> Group:
        assignee = facts.assignee_of.get(top)
        if assignee is None:
            return none_group()
        return groups.get(assignee, other_group())

    return group_of


def _by_parent(facts: GroupFacts) -> GroupOf:
    first_seen: dict[str, int] = {}

    def group_of(top: int, has_children: bool, index: int) -> Group:
        named = facts.parent_of.get(top) or (facts.rows[top] if has_children else None)
        if named is None:
            return none_group()
        return issue_group(named.ref, named.title, first_seen.setdefault(named.ref, index))

    return group_of


_BUILDERS: dict[str, Callable[[GroupFacts], GroupOf]] = {
    GROUP_VERSION: _by_version,
    GROUP_ASSIGNEE: _by_assignee,
    GROUP_PARENT: _by_parent,
}
