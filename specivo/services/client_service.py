"""Clients: list, make, change, archive and link to projects (``specivo.models.client``).

- **Rights**: ``specivo.services.client_access``.
- **Names** are unique in any case, over the whole instance. A name taken by a
  client the caller cannot see is refused too (409 ``client_name_exists``),
  without saying where that client is.
- **Keys** are made from the name unless given, never change and are never
  given to another client: clients are archived, not deleted. When the name's
  key is taken, a random ending makes it free: a number would tell how many
  such clients there are.
- **Links**: a call replaces the links the caller can see; the others stay.
  The projects are locked first, in the order of their ids.
  A chat of a project that is unlinked keeps the client's id, but the client is
  shown there, and counted for reports, only while the link exists.
- **Archived** clients stay on their chats and people. Lists leave them out
  unless asked, and nothing new can be given to them.
- **Audit**: ``client_created``, ``client_updated``, ``client_archived`` with
  ids, project ids and the names of the changed fields.

Which issues are a client's: ``specivo.services.client_issues``.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, func, select
from sqlalchemy.exc import IntegrityError

from specivo.core.exceptions import AppError, ConflictError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.client import KEY_MAX, Client, ClientProject
from specivo.models.project import Project
from specivo.schemas.client import ClientOut, ClientProjectOut, ProjectClientOut
from specivo.services import client_access
from specivo.services.meeting_service import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.schemas.client import ClientCreate, ClientProjectIn, ClientProjectsReplace, ClientUpdate

_audit = SecurityAuditService()

#: How often a generated key is made anew when somebody else took it meanwhile.
_KEY_TRIES = 3

#: By constraint: the code, the message and the field of a 409.
_TAKEN: dict[str, tuple[str, Callable[[], str], str]] = {
    "uq_clients_name": (
        "client_name_exists",
        lambda: _("A client with this name already exists. If you cannot see it, ask an administrator to link it."),
        "name",
    ),
    "uq_clients_key": ("client_key_exists", lambda: _("This key is taken by another client."), "key"),
    "uq_client_projects_dedicated": (
        "project_dedicated",
        lambda: _("One of the projects is dedicated to another client already."),
        "projects",
    ),
}


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _matching[*Ts](stmt: Select[*Ts], q: str | None, archived: bool) -> Select[*Ts]:
    """*stmt* over clients, narrowed to *q* in the name and, unless *archived*, to those in use."""
    if not archived:
        stmt = stmt.where(Client.archived_at.is_(None))
    if q and q.strip():
        stmt = stmt.where(Client.name.ilike(f"%{_escape_like(q.strip())}%", escape="\\"))
    return stmt


def _key_from(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[: KEY_MAX - 8].rstrip("-") or "client"


async def _free_key(session: AsyncSession, name: str) -> str:
    """A key for *name*: the name in ASCII, with a random ending when that is taken."""
    base = _key_from(name)
    if await session.scalar(select(Client.id).where(Client.key == base)) is None:
        return base
    return f"{base}-{secrets.token_hex(3)}"


async def _lock_projects(session: AsyncSession, project_ids: Iterable[int]) -> None:
    """Lock the projects until the transaction ends; 422 when one is gone already.

    ``FOR NO KEY UPDATE``: nobody deletes them, and another write of clients that names one of them waits.
    """
    wanted = set(project_ids)
    found = await session.scalars(
        select(Project.id).where(id_in(Project.id, wanted)).order_by(Project.id).with_for_update(key_share=True)
    )
    if set(found) != wanted:
        raise ValidationError(_("One of the projects does not exist any more"), field="projects")


async def _write(session: AsyncSession, change: Callable[[], Awaitable[None]]) -> None:
    """Run *change* in a savepoint; a broken uniqueness is the 409 of ``_TAKEN``."""
    try:
        async with session.begin_nested():
            await change()
            await session.flush()
    except IntegrityError as exc:
        for constraint, (code, message, field) in _TAKEN.items():
            if f'"{constraint}"' in str(exc.orig):
                raise AppError(code=code, message=message(), status_code=409, field=field) from None
        raise


class ClientService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def page(
        self, session: AsyncSession, reader: User, q: str | None, archived: bool, offset: int, limit: int
    ) -> tuple[list[ClientOut], int]:
        """The clients *reader* may see, by name, and how many."""
        projects = await client_access.projects_with_clients(session)
        visible = await client_access.viewable(session, reader, projects)
        stmt = _matching(select(Client).where(client_access.visible_clause(reader, visible)), q, archived)
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = await session.scalars(stmt.order_by(func.lower(Client.name), Client.id).offset(offset).limit(limit))
        return await self.to_out(session, reader, list(rows)), total

    async def get(self, session: AsyncSession, reader: User, key: str) -> Client:
        """The client *key* names, if *reader* may see it; else 404."""
        projects = await client_access.projects_with_clients(session)
        visible = await client_access.viewable(session, reader, projects)
        client = await session.scalar(
            select(Client).where(Client.key == key.strip().lower(), client_access.visible_clause(reader, visible))
        )
        if client is None:
            raise client_access.client_not_found()
        return client

    async def to_out(self, session: AsyncSession, reader: User, clients: Sequence[Client]) -> list[ClientOut]:
        """*clients*, which *reader* may see, with the projects of each they may see."""
        rows = await session.execute(
            select(ClientProject, Project)
            .join(Project, Project.id == ClientProject.project_id)
            .where(id_in(ClientProject.client_id, [c.id for c in clients]))
            .order_by(Project.key)
        )
        links = list(rows.tuples())
        projects = [project for _link, project in links]
        visible = await client_access.viewable(session, reader, projects)
        managed = await client_access.manageable(session, reader, projects)
        everywhere = client_access.sees_every_client(reader)
        out: list[ClientOut] = []
        for client in clients:
            own = [(link, project) for link, project in links if link.client_id == client.id]
            manages = everywhere or any(project.id in managed for _link, project in own)
            out.append(
                ClientOut(
                    id=client.id,
                    key=client.key,
                    name=client.name,
                    notes=client.notes if manages else None,
                    can_manage=manages,
                    archived_at=client.archived_at,
                    projects=[
                        ClientProjectOut(key=project.key, name=project.name, dedicated=link.dedicated)
                        for link, project in own
                        if project.id in visible
                    ],
                    lock_version=client.lock_version,
                    created_at=client.created_at,
                    updated_at=client.updated_at,
                )
            )
        return out

    async def clients_of(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
        q: str | None = None,
        archived: bool = False,
        offset: int = 0,
        limit: int = 200,
    ) -> tuple[list[ProjectClientOut], int]:
        """The project's clients by name, and how many; none for a *reader* who may not see them."""
        if not await client_access.viewable(session, reader, [project]):
            return [], 0
        stmt = _matching(
            select(Client, ClientProject.dedicated)
            .join(ClientProject, ClientProject.client_id == Client.id)
            .where(ClientProject.project_id == project.id),
            q,
            archived,
        )
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = await session.execute(stmt.order_by(func.lower(Client.name), Client.id).offset(offset).limit(limit))
        items = [
            ProjectClientOut(
                id=client.id, key=client.key, name=client.name, dedicated=dedicated, archived_at=client.archived_at
            )
            for client, dedicated in rows.tuples()
        ]
        return items, total

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def create(self, session: AsyncSession, data: ClientCreate, actor: User) -> Client:
        """A new client of the projects *data* names, in each of which *actor* may manage clients."""
        projects, wanted = await self._projects(session, actor, data.projects)
        await client_access.require_manage(session, actor, projects)
        await _lock_projects(session, wanted)
        client = await self._add(session, data, wanted)
        await session.refresh(client)
        await self._log(session, AuditEvent.CLIENT_CREATED, client, actor, project_ids=sorted(wanted))
        return client

    async def _add(self, session: AsyncSession, data: ClientCreate, projects: dict[int, bool]) -> Client:
        """Store the client and its links; a generated key that somebody else took meanwhile is made anew."""
        tries = 1 if data.key else _KEY_TRIES
        while True:
            client = Client(name=data.name, key=data.key or await _free_key(session, data.name), notes=data.notes)
            try:
                await _write(session, partial(self._insert, session, client, projects))
            except AppError as exc:
                tries -= 1
                if exc.code != "client_key_exists" or not tries:
                    raise
            else:
                return client

    async def _insert(self, session: AsyncSession, client: Client, projects: dict[int, bool]) -> None:
        session.add(client)
        await session.flush()
        session.add_all(self._links(client.id, projects))

    async def update(self, session: AsyncSession, key: str, data: ClientUpdate, actor: User) -> Client:
        """Change the name, the notes, or archive the client and bring it back."""
        client = await self._for_change(session, key, data.lock_version, actor)
        wanted: dict[str, Any] = {
            name: getattr(data, name) for name in ("name", "notes") if name in data.model_fields_set
        }
        changed = [name for name, value in wanted.items() if getattr(client, name) != value]
        archives = data.archived is not None and data.archived != (client.archived_at is not None)
        if archives:
            changed.append("archived")
        if not changed:
            return client

        async def change() -> None:
            for name, value in wanted.items():
                setattr(client, name, value)
            if archives:
                client.archived_at = func.now() if data.archived else None

        await _write(session, change)
        await session.refresh(client)
        event = AuditEvent.CLIENT_ARCHIVED if archives and data.archived else AuditEvent.CLIENT_UPDATED
        await self._log(session, event, client, actor, changed=changed)
        return client

    async def replace_projects(
        self, session: AsyncSession, key: str, data: ClientProjectsReplace, actor: User
    ) -> Client:
        """Make the client's projects exactly those of *data*, besides the ones *actor* cannot see."""
        client = await self._for_change(session, key, data.lock_version, actor)
        named, wanted = await self._projects(session, actor, data.projects)
        await _lock_projects(session, wanted)
        linked = await client_access.projects_with_clients(session, client.id)
        visible = await client_access.viewable(session, actor, linked)
        rows = {
            row.project_id: row
            for row in await session.scalars(select(ClientProject).where(ClientProject.client_id == client.id))
            if row.project_id in visible
        }
        changed = {pid for pid in rows.keys() | wanted if pid not in rows or rows[pid].dedicated != wanted.get(pid)}
        if not changed:
            return client
        concerned = {project.id: project for project in (*linked, *named) if project.id in changed}
        await client_access.require_manage(session, actor, list(concerned.values()))
        if not client_access.sees_every_client(actor) and not await client_access.manageable(session, actor, named):
            raise ValidationError(_("Keep at least one project where you may manage clients"), field="projects")

        async def replace() -> None:
            for project_id in changed & rows.keys():
                if project_id in wanted:
                    rows[project_id].dedicated = wanted[project_id]
                else:
                    await session.delete(rows[project_id])
            session.add_all(self._links(client.id, {pid: wanted[pid] for pid in changed - rows.keys()}))
            client.updated_at = func.now()  # the version moves with the links

        await _write(session, replace)
        await session.refresh(client)
        await self._log(
            session,
            AuditEvent.CLIENT_UPDATED,
            client,
            actor,
            changed=["projects"],
            linked=sorted(changed - rows.keys()),
            unlinked=sorted(changed - wanted.keys()),
            dedicated=sorted(pid for pid, dedicated in wanted.items() if dedicated),
        )
        return client

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _for_change(self, session: AsyncSession, key: str, lock_version: int, actor: User) -> Client:
        """The client, locked, if *actor* may change it (404, 403) and saw its present version (409)."""
        client = await self.get(session, actor, key)
        await session.refresh(client, with_for_update=True)
        await client_access.require_manage_client(
            session, actor, await client_access.projects_with_clients(session, client.id)
        )
        if client.lock_version != lock_version:
            raise ConflictError(_("The client was changed by someone else; reload it and try again"))
        return client

    @staticmethod
    async def _projects(
        session: AsyncSession, actor: User, named: Sequence[ClientProjectIn]
    ) -> tuple[list[Project], dict[int, bool]]:
        """The projects *named*, and by id whether each is dedicated; 422 for one *actor* may not see."""
        projects: list[Project] = []
        found: dict[int, bool] = {}
        for item in named:
            try:
                project = await client_access.project_for_reader(session, actor, item.key)
            except NotFoundError:
                raise ValidationError(_("Unknown project: %(key)s") % {"key": item.key}, field="projects") from None
            if project.id in found:  # by its present and by a former key
                raise ValidationError(_("Name each project once"), field="projects")
            projects.append(project)
            found[project.id] = item.dedicated
        return projects, found

    @staticmethod
    def _links(client_id: int, projects: dict[int, bool]) -> list[ClientProject]:
        return [ClientProject(client_id=client_id, project_id=pid, dedicated=d) for pid, d in sorted(projects.items())]

    @staticmethod
    async def _log(session: AsyncSession, event: AuditEvent, client: Client, actor: User, **details: Any) -> None:
        await _audit.log_event(
            session,
            event,
            user_id=actor.id,
            resource_type="client",
            resource_id=client.id,
            details={**details, **principal_details(actor)},
        )
