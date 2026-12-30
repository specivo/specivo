"""Resolve a hub ref (``tag:``, ``component:``, ``metadata:``, ``version:``, ``user:`` and others) to its node.

Split from ``entity_link_nodes``, which reads the hubs once they are resolved.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.client import Client
from specivo.models.member import Member
from specivo.models.project import Project
from specivo.models.sprint import Sprint
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.api_key_scope import is_global_admin
from specivo.services.entity_link_clients import NODE_CLIENT
from specivo.services.entity_link_concepts import NODE_CONCEPT, resolve_concept
from specivo.services.entity_link_model import NodeKey
from specivo.services.entity_link_nodes import (
    COMPONENT_KEY,
    HUB_REF_SCHEMES,
    NODE_COMPONENT,
    NODE_METADATA,
    NODE_SPRINT,
    NODE_TAG,
    NODE_USER,
    NODE_VERSION,
    HubReader,
    graph_metadata_keys,
    metadata_node,
)
from specivo.services.entity_link_people import listable_people
from specivo.services.entity_link_refs import as_row_id
from specivo.services.nameable_users import viewers


def is_hub_ref(ref: str) -> bool:
    scheme, sep, _rest = ref.partition(":")
    return bool(sep) and scheme.strip().lower() in HUB_REF_SCHEMES


async def resolve_hub_root(session: AsyncSession, user: User, ref: str) -> NodeKey:
    """Resolve a hub's ref: ``tag:``, ``component:``, ``version:``, ``concept:``, ``user:``, ``client:`` and the others.

    Only what *user* may see: a concept only when a source they may see mentions it.

    A project the user cannot reach, a permission they lack and a name that
    does not exist all answer "not found", as for issues.
    """
    from specivo.core.exceptions import NotFoundError

    scheme, _sep, rest = ref.partition(":")
    scheme = scheme.strip().lower()
    rest = rest.strip()
    if scheme == NODE_USER:
        return await _resolve_user(session, user, rest)
    if scheme == NODE_CLIENT:
        return await _resolve_client(session, user, rest)
    project_key, sep, name = rest.partition("/")
    if not sep or not name.strip() or not project_key.strip():
        shape = "metadata:PROJECT_KEY/<key>/<value>" if scheme == NODE_METADATA else f"{scheme}:PROJECT_KEY/<name>"
        raise ValueError(f"A {scheme} ref is '{shape}'")
    project = await _reachable_project(session, user, project_key.strip())
    hubs = HubReader(session, user)
    readable = await hubs.issues_readable(project.id)
    if scheme in (NODE_TAG, NODE_CONCEPT):
        readable = readable or await hubs.wiki_readable(project.id)
    if not readable:
        raise NotFoundError(f"{scheme.capitalize()} {rest!r} not found")
    if scheme == NODE_CONCEPT:
        concept_id = await resolve_concept(session, project, name.strip())
        node: NodeKey = (NODE_CONCEPT, concept_id)
        if concept_id is not None:
            await hubs.load([node])
        if concept_id is None or not hubs.visible(node):
            raise NotFoundError(f"Concept {rest!r} not found")
        return node
    return await _resolve_in_project(session, project, scheme, name.strip(), rest)


async def _resolve_in_project(session: AsyncSession, project: Project, scheme: str, name: str, rest: str) -> NodeKey:
    from specivo.core.exceptions import NotFoundError

    if scheme in (NODE_COMPONENT, NODE_METADATA):
        key, value = (COMPONENT_KEY, name) if scheme == NODE_COMPONENT else _split_metadata(name)
        if key not in graph_metadata_keys(project.settings):
            raise NotFoundError(f"Metadata key {key!r} is not a graph node in {project.key}")
        return metadata_node(project.id, key, value)
    models: dict[str, type[Tag] | type[Version] | type[Sprint]] = {
        NODE_TAG: Tag,
        NODE_VERSION: Version,
        NODE_SPRINT: Sprint,
    }
    model = models[scheme]
    match = func.lower(model.name) == name.lower() if scheme == NODE_TAG else model.name == name
    order: tuple[Any, ...] = (model.id,)
    if scheme != NODE_TAG and (row_id := as_row_id(name)) is not None:
        # A version or sprint also by its id (the agenda's ref of a name a ref cannot carry); a name wins.
        order = (case((match, 0), else_=1), model.id)
        match = or_(match, model.id == row_id)
    stmt = select(model.id).where(model.project_id == project.id, match).order_by(*order).limit(1)
    hub_id = await session.scalar(stmt)
    if hub_id is None:
        raise NotFoundError(f"{scheme.capitalize()} {rest!r} not found")
    return (scheme, hub_id)


def _split_metadata(name: str) -> tuple[str, str]:
    key, sep, value = name.partition("/")
    if not sep or not key.strip() or not value.strip():
        raise ValueError("A metadata ref is 'metadata:PROJECT_KEY/<key>/<value>'")
    return key.strip(), value.strip()


async def _reachable_project(session: AsyncSession, user: User, key: str) -> Project:
    from specivo.core.exceptions import NotFoundError
    from specivo.services.project_service import ProjectService

    service = ProjectService()
    try:
        project = await service.get_by_key(session, key.upper())
        await service.require_project_access(session, project, user)
    except NotFoundError:
        raise NotFoundError(f"Project '{key}' not found") from None
    return project


async def _resolve_client(session: AsyncSession, user: User, key: str) -> NodeKey:
    """The client *key* names, if *user*, and the person an agent acts for, may see it.

    A hidden client takes the same statements as a key nobody uses.
    """
    from specivo.core.exceptions import NotFoundError
    from specivo.services import client_access

    readers = await viewers(session, user)
    client_id: int | None = None
    if not user.is_anonymous and all(client_access.sees_every_client(reader) for reader in readers):
        # Also a client that no project uses.
        client_id = await session.scalar(select(Client.id).where(Client.key == key.lower()))
    elif not user.is_anonymous:
        found = await client_access.find_for_viewers(session, readers, key)
        client_id = found[0] if found is not None else None
    if client_id is None:
        raise NotFoundError(f"Client {key!r} not found")
    return (NODE_CLIENT, client_id)


async def _resolve_user(session: AsyncSession, user: User, login: str) -> NodeKey:
    """A person the reader may see in a member list: themselves, or a member of a project whose issues they view."""
    from specivo.core.exceptions import NotFoundError
    from specivo.services.permission_service import Permission, projects_granting

    not_found = NotFoundError(f"User {login!r} not found")
    if user.is_anonymous or not login:
        raise not_found
    target_id = await session.scalar(
        select(User.id).where(func.lower(User.login) == login.lower(), User.is_anonymous.is_(False))
    )
    if target_id is None:
        raise not_found
    if target_id not in await listable_people(session, user, {target_id}):  # the user directory hides them
        raise not_found
    if target_id == user.id or is_global_admin(user):
        return (NODE_USER, target_id)
    projects = list(
        (
            await session.execute(
                select(Project).where(Project.id.in_(select(Member.project_id).where(Member.user_id == target_id)))
            )
        ).scalars()
    )
    if not await projects_granting(session, user, projects, Permission.VIEW_ISSUES, module=True):
        raise not_found
    return (NODE_USER, target_id)
