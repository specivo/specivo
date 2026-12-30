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
  ``set_issues_private`` (``private``), for the tracker of every rule too
  (``rules.<n>.target_id``);
- what each rule sets exists and can be used (``settings_checks.check_rules``,
  ``rules.<n>.target_id``), for rules the enabled block did not have before.

The checks run while the block is enabled. A disabled block is stored as
sent and checked again when it is turned on.

Trackers are global in Specivo, so "the tracker is enabled in the project"
reduces to "the tracker exists".
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.lookups import Tracker
from specivo.models.project import Project
from specivo.models.repository import MIRROR_EVENTS, RepositoryIntegration
from specivo.models.user import User
from specivo.schemas.repository import IssueMirrorSettings, RepositorySettings
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import interim

#: Providers whose ``parse_issue`` is implemented: the only ones that can mirror issues.
MIRROR_PROVIDERS: tuple[str, ...] = ("github",)

logger = logging.getLogger(__name__)

_FIELD = "settings.issue_mirror"
#: ``details.reason`` of a tracker refused because its metadata schema requires keys; a delivery
#: that fails for the same cause later keeps the same code as its reason.
REASON_TRACKER_REQUIRES_METADATA = retry.REASON_TRACKER_REQUIRES_METADATA

REASON_PRIVACY_NEEDS_PERMISSION = "privacy_needs_permission"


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


def comments_enabled(integration: RepositoryIntegration) -> bool:
    """Whether new comments are copied; only asked of an integration that mirrors issues."""
    block = mirror_settings(integration)
    return block is not None and block.comments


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


def mark_turned_on(
    integration: RepositoryIntegration, old: IssueMirrorSettings | None, new: IssueMirrorSettings | None
) -> None:
    """Remember when a save turned mirroring on (``issue_mirror_since``); nothing while it is off."""
    is_on = new is not None and new.enabled
    if not is_on:
        integration.issue_mirror_since = None
    elif old is None or not old.enabled or integration.issue_mirror_since is None:
        integration.issue_mirror_since = utcnow()


async def restart(session: AsyncSession, integration: RepositoryIntegration) -> None:
    """Another repository is connected now: what was opened there before is not new, and the old links are let go.

    The old repository can be connected again and follow them (``work.may_change``).
    Marks it left (``work.mark``) are about the old repository and go.
    """
    if integration.issue_mirror_since is not None:
        integration.issue_mirror_since = utcnow()
        await session.flush()
    await session.execute(
        update(MirroredIssue)
        .where(MirroredIssue.integration_id == integration.id)
        .values(integration_id=None)
        .execution_options(synchronize_session=False)
    )
    marks = MirroredIssue.applied[mirror_applied.MARKS]
    await session.execute(
        update(MirroredIssue)
        .where(
            MirroredIssue.project_id == integration.project_id,
            MirroredIssue.issue_id.is_(None),
            marks.op("?")(str(integration.id)),
        )
        .values(applied=func.jsonb_build_object(mirror_applied.MARKS, marks.op("-")(str(integration.id))))
        .execution_options(synchronize_session=False)
    )


async def check_on_save(
    session: AsyncSession,
    integration: RepositoryIntegration,
    project: Project,
    block: IssueMirrorSettings,
    *,
    before: IssueMirrorSettings | None,
    actor: User,
    git: User,
) -> None:
    """The database checks of an enabled block (module docstring); the first failure raises ``ValidationError``.

    *before* is the block stored until now.

    Call it once ``$git`` holds its role in the project (the assignee check is
    ``$git``'s), inside the transaction of the save.
    """
    from specivo.services import issue_read_rule
    from specivo.services.issue_mirror.settings_checks import check_rules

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
    await _check_tracker_metadata(session, project, tracker)
    await _check_privacy(session, project, tracker, block, actor, field="private")
    checked = before if before is not None and before.enabled else None
    await check_rules(session, project, block, git, before=checked)
    await _check_privacy_of_rules(session, project, block, actor, before=checked)
    if block.assignee_id is not None:
        from specivo.services.issue_assignees import check_assignee

        await check_assignee(session, project, block.assignee_id, git, field=f"{_FIELD}.assignee_id")
    await _check_people(session, integration, project, block, git)


async def _check_privacy_of_rules(
    session: AsyncSession,
    project: Project,
    block: IssueMirrorSettings,
    actor: User,
    *,
    before: IssueMirrorSettings | None,
) -> None:
    """:func:`_check_privacy` for the tracker of every rule: a rule is no way around it.

    Rules of the block *before* passed it, for the privacy it had.
    """
    from specivo.services.issue_mirror.settings_checks import rules_to_check

    first: dict[int, int] = {}
    passed = before if before is not None and before.private == block.private else None
    for index, rule in rules_to_check(block, passed).items():
        if rule.target == "tracker":
            first.setdefault(rule.target_id, index)
    if not first:
        return
    rows = await session.scalars(select(Tracker).where(Tracker.id.in_(first)))
    for tracker in sorted(rows, key=lambda row: first[row.id]):
        await _check_privacy(session, project, tracker, block, actor, field=f"rules.{first[tracker.id]}.target_id")


async def _check_privacy(
    session: AsyncSession, project: Project, tracker: Tracker, block: IssueMirrorSettings, actor: User, *, field: str
) -> None:
    """A privacy other than the tracker's default needs ``set_issues_private``.

    The actor's own, and for an agent working for a person, the person's too
    (``agent_write_guard.issue_privacy``, which audits the refusal); either
    refusal is a field error on *field*.
    """
    if block.private == tracker.private_by_default:
        return
    from specivo.services import agent_write_guard
    from specivo.services.acting_principal import OnBehalfOfError
    from specivo.services.permission_service import Permission, check_permission

    message = _("Choosing a privacy other than the tracker's default needs the permission to set issue privacy.")
    details = {"reason": REASON_PRIVACY_NEEDS_PERMISSION}
    if not await check_permission(actor, project.id, Permission.SET_ISSUES_PRIVATE, session):
        raise ValidationError(message, field=f"{_FIELD}.{field}", details=details)
    try:
        await agent_write_guard.issue_privacy(session, actor, project.id)
    except OnBehalfOfError as exc:
        raise ValidationError(message, field=f"{_FIELD}.{field}", details=details) from exc


async def _check_people(
    session: AsyncSession,
    integration: RepositoryIntegration,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
) -> None:
    """Every person to notify can see the issues the mirror would create (``settings_checks``)."""
    from specivo.services.issue_mirror.settings_checks import notify_list_refusal

    refusal = await notify_list_refusal(
        session, project, block, git, private=effective_private(block, integration, project)
    )
    if refusal is not None:
        raise refusal


async def _check_tracker_metadata(session: AsyncSession, project: Project, tracker: Tracker) -> None:
    """A tracker whose metadata schema in *project* requires keys cannot take mirrored issues: they have none."""
    if await required_metadata_keys(session, project.id, tracker.id):
        raise ValidationError(
            _("This tracker requires metadata in this project, which mirrored issues cannot fill. Choose another."),
            field=f"{_FIELD}.tracker_id",
            details={"reason": REASON_TRACKER_REQUIRES_METADATA},
        )


async def required_metadata_keys(session: AsyncSession, project_id: int, tracker_id: int) -> list[str]:
    """The keys the issue metadata schemas of *project_id* and *tracker_id* require, each once."""
    from specivo.services.metadata_schema_service import MetadataSchemaService

    keys: list[str] = []
    for schema in await MetadataSchemaService().schemas_for(session, project_id, tracker_id, "issue"):
        required = (schema.schema_definition or {}).get("required")
        if isinstance(required, list):
            keys.extend(str(key) for key in required)
    return list(dict.fromkeys(keys))


def _audit_details(block: IssueMirrorSettings) -> dict[str, Any]:
    return {
        "tracker_id": block.tracker_id,
        "assignee_id": block.assignee_id,
        "private": block.private,
        "comments": block.comments,
        "notify_user_ids": list(block.notify_user_ids),
        "milestones": block.milestones,
        # Names a manager typed are left out, like every name from the forge.
        "rules": [[rule.source, rule.target, rule.target_id] for rule in block.rules],
        "filters": {
            "with_labels": len(block.filters.with_labels),
            "without_labels": len(block.filters.without_labels),
            "skip_bots": block.filters.skip_bots,
        },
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
    """The audit row of a save: mirroring turned on, off (:func:`audit_turned_off`), or changed.

    Nothing when the block did not change, or stayed off. A failed audit
    never fails the save.
    """
    from specivo.services.security_audit_service import AuditEvent

    was_on = old is not None and old.enabled
    is_on = new is not None and new.enabled
    if not was_on and not is_on:
        return
    if was_on and is_on and old == new:
        return
    if not is_on or new is None:
        await audit_turned_off(session, integration, actor=actor, request=request)
        return
    event = AuditEvent.ISSUE_MIRROR_SETTINGS_CHANGED if was_on else AuditEvent.ISSUE_MIRROR_ENABLED
    await log_mirror_event(session, integration, event, _audit_details(new), actor=actor, request=request)


async def audit_turned_off(
    session: AsyncSession,
    integration: RepositoryIntegration,
    *,
    actor: User,
    request: Any = None,
    deleted: bool = False,
) -> None:
    """The ``issue_mirror_disabled`` row: mirroring turned off, or its integration *deleted* while on.

    ``waiting_at_turn_off`` counts the deliveries still waiting then;
    each is dropped as it comes due (reason ``mirroring_off``), or with the
    integration.
    """
    from specivo.core.constants import ISSUE_MIRROR_BACKLOG_MAX
    from specivo.services.repository_delivery_retry import waiting_count
    from specivo.services.security_audit_service import AuditEvent

    cap = ISSUE_MIRROR_BACKLOG_MAX + 1
    waiting = sum([await waiting_count(session, integration.id, event, cap=cap) for event in MIRROR_EVENTS])
    details: dict[str, Any] = {"waiting_at_turn_off": waiting}
    if deleted:
        details["integration_deleted"] = True
    await log_mirror_event(
        session, integration, AuditEvent.ISSUE_MIRROR_DISABLED, details, actor=actor, request=request
    )


async def log_mirror_event(
    session: AsyncSession,
    integration: RepositoryIntegration,
    event: Any,
    details: dict[str, Any],
    *,
    actor: User,
    request: Any,
) -> None:
    """An audit row about the mirror of *integration*."""
    from specivo.services.security_audit_service import SecurityAuditService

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
