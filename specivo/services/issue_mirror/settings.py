"""The ``issue_mirror`` settings block of a repository integration: reading it, and the checks on save.

The shape is :class:`~specivo.schemas.repository.IssueMirrorSettings`; its
own rules (types, a tracker while enabled, at most 20 unique people) come from
Pydantic, all at once. The checks here read the database and stop at the
first failure, with the field path of the error envelope
(``settings.issue_mirror.<field>``):

- the provider's issues can be mirrored (``enabled``);
- the tracker exists and has a default status: the Issue mirror role has no
  workflow transitions, so a new issue starts in it (``tracker_id``);
- the project's issue tracking module is on (``enabled``);
- ``$git`` may assign issues of the project to the default assignee
  (``assignee_id``), checked once ``$git`` holds its role;
- every person to notify is active, not a service account, and can see
  issues in the project, and private ones when the mirror creates private
  issues (``settings_checks.can_see_private``) (``notify_user_ids.<n>``);
- a privacy other than the tracker's default needs the saver's
  ``set_issues_private`` (``private``).

The checks run while the block is enabled. A disabled block is stored as
sent and checked again when it is turned on.

Trackers are global in Specivo, so "the tracker is enabled in the project"
reduces to "the tracker exists".
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.lookups import Tracker
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.models.user import User
from specivo.schemas.repository import IssueMirrorSettings, RepositorySettings
from specivo.services.issue_mirror import interim

#: Providers whose ``parse_issue`` is implemented: the only ones that can mirror issues.
MIRROR_PROVIDERS: tuple[str, ...] = ("github",)

logger = logging.getLogger(__name__)

_FIELD = "settings.issue_mirror"


def mirror_settings(integration: RepositoryIntegration) -> IssueMirrorSettings | None:
    """The stored block, or None when it was never set (or no longer reads as one)."""
    raw = (integration.settings or {}).get("issue_mirror")
    if not isinstance(raw, dict):
        return None
    try:
        return IssueMirrorSettings.model_validate(raw, strict=False)
    except ValueError:
        return None


def mirroring_enabled(integration: RepositoryIntegration) -> bool:
    """Whether the integration mirrors issues now: active, a provider that can, and switched on."""
    block = mirror_settings(integration)
    return integration.is_active and integration.provider in MIRROR_PROVIDERS and block is not None and block.enabled


def supports_mirroring(provider: str) -> bool:
    return provider in MIRROR_PROVIDERS


def effective_private(
    block: IssueMirrorSettings,
    integration: RepositoryIntegration,
    project: Project,
    *,
    repository_private: bool | None = None,
) -> bool:
    """Whether new issues will be private: the setting, or forced (:func:`interim.forced_private`).

    *repository_private* is what the delivery at hand says; else the last
    verified delivery's (``external_repo_private``) counts.
    """
    seen = integration.external_repo_private if repository_private is None else repository_private
    return block.private or interim.forced_private(repository_private=seen, project_public=bool(project.is_public))


def merged_settings(stored: dict[str, Any] | None, sent: dict[str, Any]) -> dict[str, Any]:
    """The settings to validate for a PATCH: *sent*, with the stored ``issue_mirror`` when *sent* leaves it out.

    ``"issue_mirror": null`` is refused once a block is stored: turning mirroring
    off is ``enabled: false``. With nothing stored it is what a read returned, and
    it is kept, so settings read back and sent again save.
    """
    previous = (stored or {}).get("issue_mirror")
    if "issue_mirror" in sent:
        if sent["issue_mirror"] is None and isinstance(previous, dict):
            raise ValidationError(_("Turn mirroring off with enabled: false instead."), field=_FIELD)
        return sent
    return {**sent, "issue_mirror": previous} if isinstance(previous, dict) else sent


def provider_check(provider: str, settings: RepositorySettings) -> None:
    """422 on ``settings.issue_mirror.enabled`` for a provider whose issues cannot be mirrored."""
    block = settings.issue_mirror
    if block is not None and block.enabled and not supports_mirroring(provider):
        raise ValidationError(_("Issues of this provider cannot be mirrored yet."), field=f"{_FIELD}.enabled")


async def check_on_save(
    session: AsyncSession,
    integration: RepositoryIntegration,
    project: Project,
    block: IssueMirrorSettings,
    *,
    actor: User,
    git: User,
) -> None:
    """The database checks of an enabled block (module docstring); the first failure raises ``ValidationError``.

    Call it once ``$git`` holds its role in the project (the assignee check is
    ``$git``'s), inside the transaction of the save.
    """
    from specivo.services import issue_read_rule

    if not block.enabled:
        return
    if not await issue_read_rule.module_on(session, project.id):
        raise ValidationError(_("Turn on issue tracking in this project first."), field=f"{_FIELD}.enabled")
    tracker = await session.get(Tracker, block.tracker_id) if block.tracker_id is not None else None
    if tracker is None:
        raise ValidationError(_("This tracker does not exist."), field=f"{_FIELD}.tracker_id")
    if tracker.default_status_id is None:
        raise ValidationError(
            _("Give this tracker a default status first: mirrored issues start in it."),
            field=f"{_FIELD}.tracker_id",
        )
    await _check_privacy(session, project, tracker, block, actor)
    if block.assignee_id is not None:
        from specivo.services.issue_assignees import check_assignee

        await check_assignee(session, project, block.assignee_id, git, field=f"{_FIELD}.assignee_id")
    await _check_people(session, integration, project, block, git)


async def _check_privacy(
    session: AsyncSession, project: Project, tracker: Tracker, block: IssueMirrorSettings, actor: User
) -> None:
    """A privacy other than the tracker's default needs ``set_issues_private``.

    The actor's own, and for an agent working for a person, the person's too
    (``agent_write_guard.issue_privacy``, which audits the refusal); either
    refusal is a field error on ``private``.
    """
    if block.private == tracker.private_by_default:
        return
    from specivo.services import agent_write_guard
    from specivo.services.acting_principal import OnBehalfOfError
    from specivo.services.permission_service import Permission, check_permission

    message = _("Choosing a privacy other than the tracker's default needs the permission to set issue privacy.")
    if not await check_permission(actor, project.id, Permission.SET_ISSUES_PRIVATE, session):
        raise ValidationError(message, field=f"{_FIELD}.private")
    try:
        await agent_write_guard.issue_privacy(session, actor, project.id)
    except OnBehalfOfError as exc:
        raise ValidationError(message, field=f"{_FIELD}.private") from exc


async def _check_people(
    session: AsyncSession,
    integration: RepositoryIntegration,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
) -> None:
    """Every person to notify is a real, active person who can see the issues the mirror would create.

    Issues in the project, by their roles; private ones too when the issues
    will be private (``settings_checks.can_see_private``, the one place of
    that rule).
    """
    ids = list(block.notify_user_ids)
    if not ids:
        return
    from specivo.services.issue_mirror.settings_checks import can_see_private
    from specivo.services.issue_service import IssueService

    # A public issue the mirror would create, never added to the session: who can see it?
    sample = Issue(project_id=project.id, is_private=False, author_id=git.id, assigned_to_id=None, on_behalf_of_id=None)
    allowed = {user.id for user in await IssueService().users_who_can_view(session, sample, ids)}
    allowed -= await _service_account_ids(session, ids)
    if effective_private(block, integration, project) and allowed:
        allowed &= await can_see_private(session, project, sorted(allowed))
    for index, user_id in enumerate(ids):
        if user_id not in allowed:
            raise ValidationError(
                _("This person cannot be told about mirrored issues: they cannot see them, or are not a person."),
                field=f"{_FIELD}.notify_user_ids.{index}",
            )


async def _service_account_ids(session: AsyncSession, ids: Sequence[int]) -> set[int]:
    rows = await session.scalars(select(User.id).where(User.id.in_(ids), User.is_service_account.is_(True)))
    return set(rows)


def _audit_details(block: IssueMirrorSettings) -> dict[str, Any]:
    return {
        "tracker_id": block.tracker_id,
        "assignee_id": block.assignee_id,
        "private": block.private,
        "notify_user_ids": list(block.notify_user_ids),
    }


async def audit_change(
    session: AsyncSession,
    integration: RepositoryIntegration,
    old: IssueMirrorSettings | None,
    new: IssueMirrorSettings | None,
    *,
    actor: User,
    request: Any = None,
) -> None:
    """The audit row of a save: mirroring turned on, off (with the waiting deliveries it drops), or changed.

    Nothing when the block did not change, or stayed off. A failed audit
    never fails the save.
    """
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    was_on = old is not None and old.enabled
    is_on = new is not None and new.enabled
    if not was_on and not is_on:
        return
    if was_on and is_on and old == new:
        return
    if is_on and new is not None:
        event = AuditEvent.ISSUE_MIRROR_SETTINGS_CHANGED if was_on else AuditEvent.ISSUE_MIRROR_ENABLED
        details = _audit_details(new)
    else:
        from specivo.core.constants import ISSUE_MIRROR_BACKLOG_MAX
        from specivo.services.repository_delivery_retry import waiting_count

        event = AuditEvent.ISSUE_MIRROR_DISABLED
        # Waiting issues deliveries are dropped as they come due (reason mirroring_off).
        details = {
            "waiting_dropped": await waiting_count(session, integration.id, "issues", cap=ISSUE_MIRROR_BACKLOG_MAX + 1)
        }
    try:
        # Ids, flags and counts only, never text from the forge.
        await SecurityAuditService().log_event(
            session,
            event,
            user_id=actor.id,
            resource_type="repository_integration",
            resource_id=integration.id,
            project_id=integration.project_id,
            details=details,
            request=request,
        )
    except Exception:  # noqa: BLE001 - the audit never fails the save it records
        logger.warning("Audit of issue mirroring of integration %d failed", integration.id)
