"""Repository integration endpoints: CRUD, secret rotation and the delivery log.

Every route needs ``manage_project``. A private project the caller cannot
reach answers 404, like every project route. The secret is returned only by
create, rotate-secret and an update that changes the provider; the replay key
only by the route that makes it. A change (create, update, delete,
rotate-secret, the replay key) by an agent also needs its person's
``manage_project``, and a role choice for ``$git`` its person's
``manage_members`` (403 ``on_behalf_of_not_permitted``, audited); so does
a read (the list, one integration, its deliveries).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.repository import (
    IssueMirrorTryIn,
    IssueMirrorTryOut,
    IssueReplayKeyOut,
    RepositoryDeliveryOut,
    RepositoryIntegrationCreate,
    RepositoryIntegrationOut,
    RepositoryIntegrationSecretOut,
    RepositoryIntegrationUpdate,
    RepositoryIntegrationUpdateOut,
)
from specivo.services import acting_principal, agent_read_guard, agent_write_guard
from specivo.services.issue_mirror.replay import make_replay_key, remove_replay_key
from specivo.services.issue_mirror.status import mirror_status_for
from specivo.services.issue_mirror.trial import try_rules
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.repository_service import (
    RepositoryIntegrationService,
    automation_role,
    git_role_id,
    hook_url,
    integration_out,
)

router = APIRouter(prefix="/projects/{project_key}/repositories", tags=["repositories"])
_project_service = ProjectService()
_service = RepositoryIntegrationService()


async def _managed_project(project_key: str, user: User, db: AsyncSession, *, write: bool = False) -> Project:
    """The project, if the caller may manage it: 404 when they cannot see it, 403 when they cannot manage it.

    An agent's person must manage it too: ``agent_write_guard`` for a *write*, ``agent_read_guard`` for a read.
    """
    project = await _project_service.get_readable_by_key(db, project_key, user)
    if not await check_permission(user, project.id, Permission.MANAGE_PROJECT, db):
        await acting_principal.refuse_held_back_admin(db, user)
        raise PermissionDeniedError("Permission required: manage_project")
    if write:
        await agent_write_guard.project_setup_write(db, user, Permission.MANAGE_PROJECT, project.id)
    else:
        await agent_read_guard.require(db, user, Permission.MANAGE_PROJECT, project.id)
    return project


async def _check_role_choice(role_id: int | None, project: Project, user: User, db: AsyncSession) -> None:
    """Picking a role for ``$git`` other than the Automation role grants it rights: that needs ``manage_members``.

    Sending the role ``$git`` already holds changes nothing and needs nothing more.
    """
    if role_id is None or role_id == await git_role_id(db, project.id):
        return
    default = await automation_role(db)
    if default is not None and default.id == role_id:
        return
    if not await check_permission(user, project.id, Permission.MANAGE_MEMBERS, db):
        raise PermissionDeniedError("Permission required: manage_members")
    await agent_write_guard.project_setup_write(db, user, Permission.MANAGE_MEMBERS, project.id)


async def _out(
    db: AsyncSession, integration: RepositoryIntegration, project: Project, viewer: User
) -> RepositoryIntegrationOut:
    statuses = await mirror_status_for(db, [integration.id], viewer)
    return integration_out(integration, await git_role_id(db, project.id), mirror_status=statuses.get(integration.id))


async def _secret_out(
    db: AsyncSession, integration: RepositoryIntegration, project: Project, secret: str, viewer: User
) -> RepositoryIntegrationSecretOut:
    """The integration with its secret in clear, shown this once (create, rotate, a provider change)."""
    return RepositoryIntegrationSecretOut(**(await _out(db, integration, project, viewer)).model_dump(), secret=secret)


@router.get("/", response_model=list[RepositoryIntegrationOut])
async def list_repositories(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[RepositoryIntegrationOut]:
    """List the repositories connected to the project."""
    project = await _managed_project(project_key, current_user, db)
    role_id = await git_role_id(db, project.id)
    integrations = await _service.list_for_project(db, project.id)
    statuses = await mirror_status_for(db, [i.id for i in integrations], current_user)
    return [integration_out(i, role_id, mirror_status=statuses.get(i.id)) for i in integrations]


@router.post("/", response_model=RepositoryIntegrationSecretOut, status_code=status.HTTP_201_CREATED)
async def create_repository(
    project_key: str,
    data: RepositoryIntegrationCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RepositoryIntegrationSecretOut:
    """Connect a repository.

    With ``settings.merge_automation_enabled``, ``$git`` gets a project role
    (``automation_role_id``, or the Automation role). The response carries
    ``hook_url`` and the generated ``secret`` in clear; the secret is never
    shown again (use ``rotate-secret`` for a new one).
    """
    project = await _managed_project(project_key, current_user, db, write=True)
    await _check_role_choice(data.automation_role_id, project, current_user, db)
    integration, secret = await _service.create(db, project.id, data, current_user, request)
    return await _secret_out(db, integration, project, secret, current_user)


@router.get("/{integration_id}/", response_model=RepositoryIntegrationOut)
async def get_repository(
    project_key: str,
    integration_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RepositoryIntegrationOut:
    """One connected repository."""
    project = await _managed_project(project_key, current_user, db)
    integration = await _service.get(db, integration_id, project.id)
    return await _out(db, integration, project, current_user)


@router.patch("/{integration_id}/", response_model=RepositoryIntegrationUpdateOut)
async def update_repository(
    project_key: str,
    integration_id: int,
    data: RepositoryIntegrationUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RepositoryIntegrationUpdateOut:
    """Change the provider, repository name or URL, the scope, the settings, or enable/disable it.

    A new ``provider`` gives the integration a new ``hook_url`` (the old one
    answers 404 at once) and a new ``secret``, returned in this response only;
    the webhook must be set up again on the new forge.

    Turning ``settings.merge_automation_enabled`` on gives ``$git`` a project
    role: ``automation_role_id`` (needs ``manage_members`` unless it is the
    Automation role), else the role it holds, else the Automation role.

    ``settings.issue_mirror`` left out keeps the stored block; sent, it
    replaces the block whole; ``null`` is refused once a block is stored (turn it
    off with ``enabled: false``). Turning it on gives ``$git`` the Issue mirror role.

    With ``settings_version`` (as last read) the answer is 409
    ``repository_settings_changed``, and nothing is saved, when someone changed the settings,
    the address or the scope since. ``confirm_reported_name`` (``reported_repo_name`` as last read) takes over
    the name the forge reports after a rename; 409 ``repository_name_changed`` when it reports another by now.
    """
    project = await _managed_project(project_key, current_user, db, write=True)
    await _check_role_choice(data.automation_role_id, project, current_user, db)
    integration, secret = await _service.update(
        db, integration_id, project.id, data.model_dump(exclude_unset=True), actor=current_user, request=request
    )
    out = await _out(db, integration, project, current_user)
    return RepositoryIntegrationUpdateOut(**out.model_dump(), secret=secret)


@router.delete("/{integration_id}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_repository(
    project_key: str,
    integration_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Disconnect a repository. Its deliveries and commit records go; issue journals stay."""
    project = await _managed_project(project_key, current_user, db, write=True)
    await _service.delete(db, integration_id, project.id, actor=current_user, request=request)


@router.post("/{integration_id}/rotate-secret/", response_model=RepositoryIntegrationSecretOut)
async def rotate_repository_secret(
    project_key: str,
    integration_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RepositoryIntegrationSecretOut:
    """Generate a new secret, returned once. The old secret stops working at once."""
    project = await _managed_project(project_key, current_user, db, write=True)
    integration, secret = await _service.rotate_secret(db, integration_id, project.id, actor=current_user)
    return await _secret_out(db, integration, project, secret, current_user)


@router.post("/{integration_id}/issue-mirror/try/", response_model=IssueMirrorTryOut)
async def try_issue_mirror_rules(
    project_key: str,
    integration_id: int,
    data: IssueMirrorTryIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueMirrorTryOut:
    """Which mirror rules match an issue that is mirrored already, and what a new one like it would get.

    Changes nothing and asks the forge nothing: the answer goes by what the
    last delivery about the issue said. ``issue_mirror`` tries a block that is
    not saved yet. 404 when no issue of this number from this repository is
    mirrored in the project, or the caller may not see it.
    """
    project = await _managed_project(project_key, current_user, db)
    integration = await _service.get(db, integration_id, project.id)
    return await try_rules(db, integration, project, data, current_user)


@router.post("/{integration_id}/replay-key/", response_model=IssueReplayKeyOut, status_code=status.HTTP_201_CREATED)
async def make_issue_replay_key(
    project_key: str,
    integration_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> IssueReplayKeyOut:
    """Make a key for replaying the repository's open issues to the hook URL, returned once.

    The hook endpoint takes it for new issues only, never for pushes, pull
    requests or changes. An older replay key stops working at once.
    """
    project = await _managed_project(project_key, current_user, db, write=True)
    integration = await _service.get(db, integration_id, project.id)
    key = await make_replay_key(db, integration, actor=current_user, request=request)
    return IssueReplayKeyOut(replay_key=key, hook_url=hook_url(integration))


@router.delete("/{integration_id}/replay-key/", status_code=status.HTTP_204_NO_CONTENT)
async def remove_issue_replay_key(
    project_key: str,
    integration_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Remove the replay key; it stops working at once. Also 204 when there is none."""
    project = await _managed_project(project_key, current_user, db, write=True)
    integration = await _service.get(db, integration_id, project.id)
    await remove_replay_key(db, integration, actor=current_user, request=request)


@router.get("/{integration_id}/deliveries/", response_model=PaginatedResponse[RepositoryDeliveryOut])
async def list_repository_deliveries(
    project_key: str,
    integration_id: int,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[RepositoryDeliveryOut]:
    """The deliveries received for the repository, newest first, with their outcome."""
    project = await _managed_project(project_key, current_user, db)
    integration = await _service.get(db, integration_id, project.id)
    rows, total = await _service.list_deliveries(db, integration, offset=offset, limit=limit)
    return PaginatedResponse[RepositoryDeliveryOut](
        total_count=total,
        offset=offset,
        limit=limit,
        items=[RepositoryDeliveryOut.model_validate(r) for r in rows],
    )
