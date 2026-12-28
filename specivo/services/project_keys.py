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
from typing import cast

from sqlalchemy import CursorResult, literal, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from specivo.core.exceptions import ConflictError
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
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
        .where(Project.deleting_at.is_(None))
        .order_by(matches.c.rank.desc())
    )
    # Ordered retired first, so a current key overwrites an alias of the same text.
    return {asked: KeyedProject(project_id, key) for asked, project_id, key in rows}


async def rename_project_key(session: AsyncSession, project: Project, new_key: str, admin_id: int) -> int:
    """Set the current key, retain the previous key as an alias, and rekey the issues."""
    from specivo.services.entity_link_key_refresh import request_key_refresh

    # Check conflict with live projects
    conflict = await session.execute(select(Project.id).where(Project.key == new_key, Project.id != project.id))
    if conflict.scalar_one_or_none() is not None:
        raise ConflictError(message=f"Project key '{new_key}' is already in use")

    # Check conflict with aliases
    alias_conflict = await session.execute(select(ProjectKeyAlias).where(ProjectKeyAlias.old_key == new_key))
    existing_alias = alias_conflict.scalar_one_or_none()
    if existing_alias is not None:
        if existing_alias.project_id == project.id:
            # Reverting to a previous key — delete the alias
            await session.delete(existing_alias)
        else:
            raise ConflictError(message=f"Key '{new_key}' is a retired key of another project")

    # Store old key as alias
    session.add(
        ProjectKeyAlias(
            old_key=project.key,
            project_id=project.id,
            renamed_at=utcnow(),
            renamed_by_id=admin_id,
        )
    )

    # Bulk re-key all issues
    rekey_stmt = update(Issue).where(Issue.project_id == project.id).values(project_key=new_key)
    result = await session.execute(rekey_stmt)

    project.key = new_key
    await request_key_refresh(session, project.id, new_key)
    return int(cast(CursorResult, result).rowcount or 0)
