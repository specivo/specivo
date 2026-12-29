"""Who may see and change clients.

- **See**: a client is project data. Whoever may view the issues of a project
  (``view_issues``, issue tracking on) sees its clients, and of each client
  only the projects they may view themselves. Anonymous visitors see none. A
  client without such a project is the same 404 as a missing one. An
  administrator sees every client, unless their API key is limited to some
  projects.
- **Change**: ``manage_clients`` in the client's home project, also to read its
  notes, or an administrator. A new link, and a new home, also need it in that
  project (:func:`require_manage`). The people of the other projects use the
  client and change nothing, not even the link of their own project. When the
  home project is deleted, only administrators are left.
- An agent working for a person needs the same rights for both accounts, for
  reading and for writing (403 ``on_behalf_of_not_permitted``, audited).

The client of a chat or of an external participant is shown to whoever may
open that chat or see that person: :func:`client_refs` is not a read check.
An id that came with a request is resolved with :func:`named_to` or
:func:`choosable`, never with it: names could be read by trying ids.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, NoReturn

from sqlalchemy import exists, or_, select, true

from specivo.conversations import api as conversations
from specivo.conversations.schemas.people import ClientRefOut
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.core.sql_like import containing
from specivo.models.client import Client, ClientProject
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.project import Project
from specivo.services import acting_principal
from specivo.services.api_key_scope import acts_as_admin, current_project_scope
from specivo.services.permission_service import (
    Permission,
    check_module_permission,
    projects_granting,
    role_grants,
    user_memberships,
)
from specivo.services.project_readers import granting_project_ids
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User


def client_not_found() -> NotFoundError:
    """The one 404 of a client the caller may not see, or that does not exist."""
    return NotFoundError(_("Client not found"))


def sees_every_client(reader: User) -> bool:
    """Whether *reader* is an administrator whose rights no API key limits to some projects."""
    return acts_as_admin(reader) and current_project_scope() is None


async def projects_with_clients(session: AsyncSession, client_id: int | None = None) -> list[Project]:
    """The projects that have any client, or that *client_id* is linked to."""
    links = select(ClientProject.project_id).where(ClientProject.project_id == Project.id)
    if client_id is not None:
        links = links.where(ClientProject.client_id == client_id)
    return list(await session.scalars(select(Project).where(Project.deleting_at.is_(None), exists(links))))


async def viewable(session: AsyncSession, reader: User, projects: Iterable[Project]) -> set[int]:
    """The ids of *projects* whose clients *reader* may see."""
    if reader.is_anonymous:
        return set()
    return await projects_granting(session, reader, projects, Permission.VIEW_ISSUES, module=True)


async def manageable(session: AsyncSession, actor: User, projects: Iterable[Project]) -> set[int]:
    """The ids of *projects* whose clients *actor*, and the person an agent acts for, may change."""
    projects = list(projects)
    granted = await _granted(session, actor, projects)
    binding = await acting_principal.read_binding(session, actor)
    if binding is None or not granted:
        return granted
    return granted & await _granted(session, binding.person, projects) if binding.person is not None else set()


async def manages_somewhere(session: AsyncSession, user: User) -> bool:
    """Whether the clients pages are open to *user*: an administrator, or ``manage_clients`` in any project."""
    return sees_every_client(user) or bool(await granting_project_ids(session, user, Permission.MANAGE_CLIENTS))


async def links_to_clients(session: AsyncSession, user: User) -> bool:
    """:func:`manages_somewhere` for the sidebar of every page: no query for whom no role grants it.

    A public project whose non-members may manage clients does not put the entry there; its pages open all the same.
    """
    if sees_every_client(user):
        return True
    held = (await user_memberships(session, user)).values()
    if not any(role_grants(role.permissions, Permission.MANAGE_CLIENTS) for roles in held for role in roles):
        return False
    return await manages_somewhere(session, user)


async def names_shown(session: AsyncSession, reader: User, keys: Collection[str]) -> dict[str, str]:
    """The names of the projects *keys* name, by key, as far as *reader* may see them: to show a refused form again.

    A hidden project is left out like one that does not exist.
    """
    wanted = {key.strip().upper() for key in keys}
    rows = await session.scalars(select(Project).where(Project.key.in_(sorted(wanted)), Project.deleting_at.is_(None)))
    projects = list(rows)
    if sees_every_client(reader):
        return {project.key: project.name for project in projects}
    seen = await viewable(session, reader, projects)
    return {project.key: project.name for project in projects if project.id in seen}


async def projects_to_pick(
    session: AsyncSession, actor: User, q: str, offset: int = 0, limit: int = 20
) -> list[Project]:
    """The projects *actor* may link a client to whose key or name holds *q*, by name."""
    pattern = containing(q)
    matching = or_(Project.key.ilike(pattern, escape="\\"), Project.name.ilike(pattern, escape="\\"))
    rows = await session.scalars(
        select(Project).where(Project.deleting_at.is_(None), matching).order_by(Project.name, Project.id)
    )
    projects = list(rows)
    allowed = await manageable(session, actor, projects)
    return [project for project in projects if project.id in allowed][offset : offset + limit]


async def _granted(session: AsyncSession, user: User, projects: list[Project]) -> set[int]:
    holds = await projects_granting(session, user, projects, Permission.MANAGE_CLIENTS, module=True)
    return holds & await viewable(session, user, projects)


async def find_for_viewers(session: AsyncSession, viewers: Collection[User], key: str) -> tuple[int, set[int]] | None:
    """The id of the client *key* names, and its projects whose clients every one of *viewers* may see.

    None without such a project, as for a key nobody uses, and after the same statements.
    """
    projects = await projects_with_clients(session)
    seen = {project.id for project in projects}
    for viewer in viewers:
        seen &= await viewable(session, viewer, projects)
    rows = await session.execute(
        select(Client.id, ClientProject.project_id)
        .join(ClientProject, ClientProject.client_id == Client.id)
        .where(Client.key == key.strip().lower(), id_in(ClientProject.project_id, seen))
    )
    found = rows.tuples().all()
    return (found[0][0], {project_id for _client, project_id in found}) if found else None


def visible_clause(reader: User, project_ids: Collection[int]) -> ColumnElement[bool]:
    """The clients *reader* may see, who may view the clients of *project_ids* (:func:`viewable`)."""
    if sees_every_client(reader):
        return true()
    return exists(
        select(ClientProject.client_id).where(
            ClientProject.client_id == Client.id, id_in(ClientProject.project_id, project_ids)
        )
    )


async def project_for_reader(session: AsyncSession, reader: User, key: str) -> Project:
    """The project *key* names, if *reader* may see its clients; else the 404 of a project that does not exist."""
    wanted = key.strip().upper()
    project = await ProjectService().get_readable_by_key(session, wanted, reader)
    if not await viewable(session, reader, [project]):
        raise NotFoundError(f"Project '{wanted}' not found")
    return project


async def require_manage(session: AsyncSession, actor: User, projects: Collection[Project]) -> None:
    """403 unless *actor*, and the person an agent acts for, hold ``manage_clients`` in every one of *projects*."""
    refused = {project.id for project in projects} - await manageable(session, actor, projects)
    if refused:
        await _refuse(session, actor, [project for project in projects if project.id in refused])


async def require_manage_client(session: AsyncSession, actor: User, client: Client) -> None:
    """403 unless *actor* may change *client*; see the module docstring."""
    if sees_every_client(actor):
        return
    homes = list(await session.scalars(select(Project).where(Project.id == client.home_project_id)))
    if not await manageable(session, actor, homes):
        await _refuse(session, actor, homes, _("Only people who manage clients in its home project can change it"))


async def _refuse(
    session: AsyncSession, actor: User, projects: Collection[Project], message: str | None = None
) -> NoReturn:
    """403 for *projects*, where *actor* may not manage clients; audited when only an agent's person may not."""
    own = await _granted(session, actor, list(projects))
    if own:
        await acting_principal.require(session, actor, Permission.MANAGE_CLIENTS, min(own), [])
    raise PermissionDeniedError(message or _("You do not have permission to manage clients"))


async def client_refs(session: AsyncSession, project_id: int, client_ids: Iterable[int]) -> dict[int, ClientRefOut]:
    """Those of *client_ids* that are clients of the project, archived ones too, by id; not a read check."""
    wanted = set(client_ids)
    if not wanted:
        return {}
    rows = await session.scalars(
        select(Client)
        .join(ClientProject, ClientProject.client_id == Client.id)
        .where(ClientProject.project_id == project_id, id_in(Client.id, wanted))
    )
    return {row.id: ClientRefOut.model_validate(row) for row in rows}


async def named_to(session: AsyncSession, reader: User, project: Project, client_id: int) -> ClientRefOut | None:
    """The client of *project* with this id, when *reader* may know it; None else, as for an id nobody has.

    They may when they see the project's clients (:func:`viewable`, an agent's person too), or when a chat they
    may open is held with it.
    """
    ref = (await client_refs(session, project.id, {client_id})).get(client_id)
    if ref is None or await viewable(session, reader, [project]):
        return ref
    held_with = conversations.ConversationFilters(client_id=client_id)
    _chats, total = await conversations.ConversationService().list_for_reader(
        session, project.id, reader, held_with, offset=0, limit=1
    )
    return ref if total else None


async def choosable(
    session: AsyncSession, actor: User, project_id: int, client_id: int, current: int | None = None
) -> ClientRefOut | None:
    """The client *actor* chose for a chat of the project, to show it again: the chat's *current* one, or one they
    may choose (:func:`may_choose`). None for any other id, whether a client has it or not."""
    if client_id != current and not await may_choose(session, actor, project_id, client_id, current):
        return None
    return (await client_refs(session, project_id, {client_id})).get(client_id)


async def attended(session: AsyncSession, client_id: int, project_ids: Iterable[int]) -> conversations.ClientAttendance:
    """The client's external participants in *project_ids*, and the conversations of the meetings that list them.

    Not a read check: the caller keeps to meetings the reader may open.
    """
    rows = await session.execute(
        select(ExternalParticipant.id, Meeting.conversation_id)
        .outerjoin(MeetingParticipant, MeetingParticipant.external_participant_id == ExternalParticipant.id)
        .outerjoin(Meeting, Meeting.id == MeetingParticipant.meeting_id)
        .where(ExternalParticipant.client_id == client_id, id_in(ExternalParticipant.project_id, project_ids))
    )
    found = rows.tuples().all()
    return conversations.ClientAttendance(
        people=frozenset(person for person, _meeting in found),
        conversations=frozenset(meeting for _person, meeting in found if meeting is not None),
    )


async def may_choose(
    session: AsyncSession, actor: User, project_id: int, client_id: int, current: int | None = None
) -> bool:
    """Whether *actor* may give *client_id* to a chat or a person of the project: linked, not archived, visible.

    An archived client may stay where it is the *current* one.
    """
    ref = (await client_refs(session, project_id, {client_id})).get(client_id)
    if ref is None or (ref.archived and client_id != current):
        return False
    return await check_module_permission(session, actor, project_id, Permission.VIEW_ISSUES)
