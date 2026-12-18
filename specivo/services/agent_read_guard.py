"""Reads gated on a write permission, bound to the person an agent works for.

A read gated on a ``READ`` permission (``view_*``) binds an agent to its
person inside ``check_permission`` already. Some reads are gated on a
permission that is otherwise for changes (``WRITE_GATING_READS`` in
``permission_kinds``): a project's webhooks and repository integrations
(``manage_project``), its agent sessions, the wiki trash
(``delete_wiki_pages``). ``check_permission`` cannot tell such a read from a
write, so each of these reads asks here as well:

- :func:`require`, for a read the caller refuses without the permission: the
  caller checks the actor first (its own 403, or 404 where a person gets
  404), then this refuses an agent whose person does not hold the
  permission with the same 403 a person gets, code
  ``on_behalf_of_not_permitted`` (``on_behalf_of_inactive`` for a person
  who is not active), audited as ``on_behalf_of_refused``.
- :func:`holds`, for a read that shows more to holders of the permission
  (a list that adds rows): False for an agent whose person does not hold
  it, with no audit row, as a narrowed list writes none.

A person, a person's own key, an autonomous agent and a signed-in session are
not bound. Asking about a ``WRITE`` permission raises ``ValueError``: a new
read gated on a write permission is classified first (``permission_kinds``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.services import acting_principal, agent_write_guard
from specivo.services.permission_kinds import PermissionKind, kind_of
from specivo.services.permission_service import Permission, check_permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


def _gating(permission: Permission) -> bool:
    """Whether reads gated on *permission* need a check here (``WRITE_GATING_READS``); raise for a ``WRITE`` one."""
    kind = kind_of(permission)
    if kind is PermissionKind.WRITE:
        raise ValueError(f"{permission} gates no read: classify it as WRITE_GATING_READS in permission_kinds first")
    return kind is PermissionKind.WRITE_GATING_READS


async def require(session: AsyncSession, actor: User, permission: Permission, project_id: int) -> None:
    """Refuse *actor*'s read gated on *permission* in *project_id* when its person does not hold it (module docstring).

    The caller has checked *actor* already.
    """
    if not _gating(permission):
        return
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    code = await acting_principal.person_refusal(session, actor, permission, project_id)
    if code is None:
        return
    await acting_principal.audit_refusal(session, actor, principal, permission, project_id, code)
    raise acting_principal.refusal_error(code, reading=True)


async def managed_project(session: AsyncSession, key: str, actor: User, permission: Permission) -> Project:
    """Project *key* for a read gated on *permission*: 404 unless reachable, 403 without it, then :func:`require`.

    The read counterpart of ``agent_write_guard.managed_project``.
    """
    project = await agent_write_guard.permitted_project(session, key, actor, permission)
    await require(session, actor, permission, project.id)
    return project


async def holds(session: AsyncSession, user: User, permission: Permission, project_id: int) -> bool:
    """Whether *user* holds *permission* in *project_id* for a read, and an agent's person too (no audit row)."""
    if not await check_permission(user, project_id, permission, session):
        return False
    if not _gating(permission):
        return True
    return await acting_principal.person_refusal(session, user, permission, project_id) is None
