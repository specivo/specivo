"""Which project a key names: its current key, or a retired key of a renamed project (an alias).

The one rule, for a single key (``ProjectService.get_by_key``) and for many
at once (:func:`resolve_project_keys`: ref checks today; meant for the
wiki-link renderer's ``[[KEY:Page]]`` too). Keys are matched in upper case. A current key wins over
an alias, so a key that is both (a project created with another project's
retired key) names the project that has it now.

This is a lookup, not a permission check: it answers for any reader and
ignores the API key's project limit. A caller shows nothing of the answer
(least of all the current key behind an alias, which tells that the project
exists and what it is called now) unless the reader may see the project or
the item the key leads to.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from specivo.models.project import Project, ProjectKeyAlias

#: The rank of a match: a current key before a retired one.
_CURRENT = 0
_RETIRED = 1


@dataclass(frozen=True, slots=True)
class KeyedProject:
    """The project a key names: its id and its current key."""

    id: int
    key: str


def key_matches(keys: Iterable[str]) -> Subquery:
    """``(asked key, project id, rank)`` of every project *keys* (upper case) name; rank 0 = current key.

    The statement both lookups are built on; order by rank to prefer the
    current key.
    """
    wanted = sorted({key.upper() for key in keys})
    return union_all(
        select(Project.key.label("asked"), Project.id.label("project_id"), literal(_CURRENT).label("rank")).where(
            Project.key.in_(wanted)
        ),
        select(
            ProjectKeyAlias.old_key.label("asked"),
            ProjectKeyAlias.project_id.label("project_id"),
            literal(_RETIRED).label("rank"),
        ).where(ProjectKeyAlias.old_key.in_(wanted)),
    ).subquery()


async def resolve_project_keys(session: AsyncSession, keys: Iterable[str]) -> dict[str, KeyedProject]:
    """The project each of *keys* names, by the key in upper case; keys that name none are left out.

    One statement for any number of keys. See the module docstring: no
    permission is checked here.
    """
    wanted = {key.upper() for key in keys if key}
    if not wanted:
        return {}
    matches = key_matches(wanted)
    rows = await session.execute(
        select(matches.c.asked, Project.id, Project.key)
        .join(Project, Project.id == matches.c.project_id)
        .order_by(matches.c.rank.desc())
    )
    # Ordered retired first, so a current key overwrites an alias of the same text.
    return {asked: KeyedProject(project_id, key) for asked, project_id, key in rows}
