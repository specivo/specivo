"""Private journal note visibility for single projects and batched readers."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum, auto

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.sql_ids import id_in
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.permission_service import Permission, check_permission, projects_granting

_PERMISSION = Permission.VIEW_PRIVATE_NOTES


class NoteGrant(Enum):
    """How much of a visible item's history the reader may see in its project."""

    HIDDEN = auto()
    PUBLIC = auto()
    OWN = auto()
    ALL = auto()

    def allows(self, private: bool, is_author: bool) -> bool:
        if self is NoteGrant.HIDDEN:
            return False
        return not private or self is NoteGrant.ALL or (self is NoteGrant.OWN and is_author)

    def clause(self, reader_id: int) -> ColumnElement[bool]:
        if self is NoteGrant.HIDDEN:
            return false()
        if self is NoteGrant.ALL:
            return Journal.id.is_not(None)
        public = Journal.is_private.is_(False)
        return or_(public, Journal.user_id == reader_id) if self is NoteGrant.OWN else public


async def project_grant(session: AsyncSession, reader: User, project_id: int) -> NoteGrant:
    """A bound agent needs its person's permission even for the agent's own private notes."""
    binding = await acting_principal.read_binding(session, reader)
    if binding is not None:
        if binding.person is None:
            return NoteGrant.HIDDEN
        if not await check_permission(binding.person, project_id, _PERMISSION, session):
            return NoteGrant.PUBLIC
    if await check_permission(reader, project_id, _PERMISSION, session):
        return NoteGrant.ALL
    return NoteGrant.OWN


@dataclass(frozen=True, slots=True)
class NoteGrants:
    """The same grants across many projects. None for own means unbound authorship."""

    reader_id: int
    own_projects: set[int] | None
    all_projects: set[int]
    active: bool = True

    def allows(self, note: Journal) -> bool:
        if not self.active:
            grant = NoteGrant.HIDDEN
        elif note.project_id in self.all_projects:
            grant = NoteGrant.ALL
        elif self.own_projects is None or note.project_id in self.own_projects:
            grant = NoteGrant.OWN
        else:
            grant = NoteGrant.PUBLIC
        return grant.allows(note.is_private, note.user_id == self.reader_id)

    def clause(self) -> ColumnElement[bool]:
        if not self.active:
            return false()
        own = Journal.user_id == self.reader_id
        if self.own_projects is not None:
            own = and_(own, id_in(Journal.project_id, sorted(self.own_projects)))
        return or_(Journal.is_private.is_(False), own, id_in(Journal.project_id, sorted(self.all_projects)))


async def batch_grants(session: AsyncSession, reader: User, projects: Iterable[Project]) -> NoteGrants:
    """Resolve the permission in batches for both the reader and any person who binds them."""
    binding = await acting_principal.read_binding(session, reader)
    candidates = list(projects)
    if binding is None:
        return NoteGrants(reader.id, None, await projects_granting(session, reader, candidates, _PERMISSION))
    if binding.person is None:
        return NoteGrants(reader.id, set(), set(), active=False)
    own = await projects_granting(session, binding.person, candidates, _PERMISSION)
    all_notes = await projects_granting(session, reader, (p for p in candidates if p.id in own), _PERMISSION)
    return NoteGrants(reader.id, own, all_notes)


async def grants_for_projects(session: AsyncSession, reader: User, project_ids: Iterable[int]) -> NoteGrants:
    """Resolve a batch whose caller knows only the project ids."""
    ids = sorted(set(project_ids))
    projects = await session.scalars(select(Project).where(id_in(Project.id, ids))) if ids else ()
    return await batch_grants(session, reader, projects)
