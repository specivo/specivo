"""Version sharing after a project moves to another tree.

``tree`` and ``hierarchy`` sharing reach up to the root of the version's
project tree, so setting either needs ``manage_versions`` in the root
(``version_service``). A project that moves under a different root takes its
versions along: one shared that way would then reach the new tree's projects
although nobody who manages versions there allowed it. :func:`narrow_after_move`
downgrades such versions in the moved subtree to ``descendants`` (each with a
``version_updated`` audit row, reason ``project_moved``), unless the mover
manages versions in the new root (an agent's person too). A project moved to
the top becomes its own root, which reaches nothing new: nothing changes then.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import String, cast, or_, select

from specivo.models.project import Project
from specivo.models.version import Version
from specivo.services import acting_principal
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: Sharing values that reach above the version's project (``version_service``).
ROOT_REACHING = ("tree", "hierarchy")
#: What a root-reaching version becomes after an unauthorised move.
NARROWED = "descendants"


def root_label(path: str) -> str:
    """The first label of an ltree *path*: the root project's."""
    return path.split(".", 1)[0]


async def root_of(session: AsyncSession, project: Project) -> Project:
    """The root of *project*'s tree (*project* itself for a root); a tree is a few levels deep."""
    root = project
    while root.parent_id is not None:
        parent = await session.get(Project, root.parent_id)
        if parent is None:
            break
        root = parent
    return root


async def _manages_versions(session: AsyncSession, actor: User, project_id: int) -> bool:
    if not await check_permission(actor, project_id, Permission.MANAGE_VERSIONS, session):
        return False
    return await acting_principal.person_refusal(session, actor, Permission.MANAGE_VERSIONS, project_id) is None


async def narrow_after_move(
    session: AsyncSession, project: Project, old_root: str, actor: User, request: Request | None = None
) -> list[int]:
    """Downgrade the moved subtree's root-reaching versions (module docstring); the ids changed."""
    if project.parent_id is None or root_label(project.path) == old_root:
        return []
    root = await root_of(session, project)
    if await _manages_versions(session, actor, root.id):
        return []
    in_subtree = or_(Project.id == project.id, cast(Project.path, String).like(f"{project.path}.%"))
    stmt = (
        select(Version, Project.key)
        .join(Project, Project.id == Version.project_id)
        .where(in_subtree, Version.sharing.in_(ROOT_REACHING))
        .with_for_update(of=Version)
    )
    changed: list[int] = []
    audit = SecurityAuditService()
    for version, key in (await session.execute(stmt)).all():
        before = version.sharing
        version.sharing = NARROWED
        changed.append(version.id)
        await audit.log_event(
            session=session,
            event_type=AuditEvent.VERSION_UPDATED,
            user_id=actor.id,
            project_id=version.project_id,
            resource_type="version",
            resource_id=version.id,
            details={
                "project_key": key,
                "version_id": version.id,
                "sharing_from": before,
                "sharing_to": NARROWED,
                "reason": "project_moved",
            },
            request=request,
        )
    await session.flush()
    return changed
