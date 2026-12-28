"""RepositoryIntegrationService — connect forge repositories to a project and read their delivery log.

Each integration gets its own hook URL (``/hooks/{provider}/{public_id}/``)
and secret. The secret is generated here (32 random bytes, hex), stored as a
``secret_box`` token (purpose ``repo-integration-secret``) and returned in
clear only by the call that set it: create, rotate, and an update that
changes the provider (the hook URL names the provider, so the forge's webhook
has to be set up again anyway). Rotation replaces it at once; there is no
grace period for the old one.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.app_url import prefixed
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.hooks.providers import provider_label
from specivo.hooks.repo_url import (
    COMPATIBLE_PROVIDERS,
    KNOWN_HOSTS,
    is_ssh_address,
    parse_repo_address,
    repo_name_in_path,
)
from specivo.models.lookups import IssueStatus
from specivo.models.repository import (
    IssueCommitLink,
    IssuePullRequestLink,
    PullRequest,
    RepositoryCommit,
    RepositoryDelivery,
    RepositoryIntegration,
    RepositoryRelease,
)
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.repository import (
    DEVELOPMENT_KINDS,
    DevelopmentBranchOut,
    DevelopmentCiRunOut,
    DevelopmentCommitOut,
    DevelopmentDeploymentOut,
    DevelopmentEnvironmentOut,
    DevelopmentPullRequestOut,
    DevelopmentReleaseOut,
    DevelopmentRepositoryOut,
    DevelopmentReviewOut,
    DevelopmentSummaryOut,
    DevelopmentTimelineItemOut,
    IssueDevelopmentOut,
    IssueMirrorSettings,
    IssueMirrorStatusOut,
    RepositoryIntegrationCreate,
    RepositoryIntegrationOut,
    RepositorySettings,
)
from specivo.services import repository_git_membership as git_membership
from specivo.services.issue_mirror import settings as mirror_settings
from specivo.services.issue_mirror.rename import confirms_rename, reported_url
from specivo.services.issue_mirror.text import mirror_host
from specivo.services.repository_settings_version import (
    check_settings_version,
    confirm_reported_name,
    settings_version,
)

logger = logging.getLogger(__name__)

REPO_INTEGRATION_SECRET_PURPOSE = "repo-integration-secret"  # noqa: S105


def generate_secret() -> str:
    """A new integration secret: 32 random bytes, hex encoded."""
    return secrets.token_hex(32)


def hook_path(integration: RepositoryIntegration) -> str:
    """The hook path, stealth prefix included."""
    return prefixed(f"/hooks/{integration.provider}/{integration.public_id}/")


def hook_url(integration: RepositoryIntegration) -> str:
    """The absolute URL to paste into the forge, built on ``APP_URL``."""
    return get_settings().app_url.rstrip("/") + hook_path(integration)


def integration_out(
    integration: RepositoryIntegration,
    git_role_id: int | None = None,
    *,
    mirror_status: IssueMirrorStatusOut | None = None,
) -> RepositoryIntegrationOut:
    """The API shape.

    *git_role_id* is the project role ``$git`` holds, shown while merge
    automation or issue mirroring is on. *mirror_status* comes from
    ``issue_mirror.status.mirror_status_for``; a provider that cannot mirror
    issues shows none, one that can shows an empty status without it.
    """
    from specivo.services.issue_mirror.settings import supports_mirroring

    settings = RepositorySettings.model_validate(integration.settings or {}, strict=False)
    mirror_on = settings.issue_mirror is not None and settings.issue_mirror.enabled
    status = (mirror_status or IssueMirrorStatusOut()) if supports_mirroring(integration.provider) else None
    return RepositoryIntegrationOut(
        id=integration.id,
        public_id=integration.public_id,
        project_id=integration.project_id,
        provider=integration.provider,
        repo_full_name=integration.repo_full_name,
        reported_repo_name=integration.reported_repo_name,
        reported_repo_url=reported_url(integration),
        repo_url=integration.repo_url,
        default_branch=integration.default_branch,
        scope=integration.scope,
        settings=settings,
        settings_version=settings_version(integration, settings),
        is_active=integration.is_active,
        last_delivery_at=integration.last_delivery_at,
        hook_url=hook_url(integration),
        automation_role_id=git_role_id if settings.merge_automation_enabled or mirror_on else None,
        issue_mirror_status=status,
        repository_private=integration.external_repo_private,
        has_replay_key=integration.replay_key_encrypted is not None,
        created_at=integration.created_at,
        updated_at=integration.updated_at,
    )


def check_repository_address(provider: str, repo_full_name: str, repo_url: str) -> str:
    """Check that provider, repository and URL agree; returns the URL to store.

    Read with ``specivo.hooks.repo_url``. On a known host (github.com,
    gitlab.com, codeberg.org) the provider must be the host's and the
    repository the one the URL names, and the URL is stored cut back to the
    repository root. On another host the repository must appear in the URL
    path; the URL is stored as given, except that an SSH address becomes the
    web URL. A mismatch is a 422 naming the field at fault.
    """
    address = parse_repo_address(repo_url, provider)
    if address is None:
        raise ValidationError(
            "The URL does not point at a repository: use its web address, such as https://example.org/owner/repository.",
            field="repo_url",
        )
    if address.known_host:
        host_provider = KNOWN_HOSTS[address.host]
        if provider not in COMPATIBLE_PROVIDERS[host_provider]:
            raise ValidationError(
                f"{address.host} repositories use the {provider_label(host_provider)} provider.", field="provider"
            )
        if address.repo_full_name.lower() != repo_full_name.lower():
            raise ValidationError(
                f"The repository does not match the URL, which names {address.repo_full_name}.",
                field="repo_full_name",
            )
        return address.url
    if not repo_name_in_path(repo_full_name, address.path):
        raise ValidationError(
            f"The repository does not match the URL: {repo_full_name} is not in its path.", field="repo_full_name"
        )
    return address.url if is_ssh_address(repo_url) else repo_url.strip()


class RepositoryAlreadyConnectedError(AppError):
    def __init__(self) -> None:
        super().__init__(
            code="repository_already_connected",
            message="This repository is already connected to the project.",
            status_code=409,
            field="repo_full_name",
        )


# The $git membership lives in repository_git_membership; these names stay importable from here.
automation_role = git_membership.automation_role
git_role_id = git_membership.git_role_id


#: What an update did to the address (:func:`_apply_address`).
_ADDRESS_SAME = None
_ADDRESS_URL = "url"
_ADDRESS_HOST = "host"
_ADDRESS_REPOSITORY = "repository"


def _apply_address(integration: RepositoryIntegration, data: dict[str, Any]) -> str | None:
    """Set the sent provider, repository, URL, scope and state on *integration*; how the address changed.

    Provider, repository and URL are checked together whenever one is sent.
    :data:`_ADDRESS_URL` when only the URL changed (same provider, same
    repository name, case ignored), :data:`_ADDRESS_HOST` when its host did,
    :data:`_ADDRESS_REPOSITORY` when the provider or the repository did, None when nothing did or when the name
    the forge reported after a rename was confirmed.
    """
    if any(data.get(f) is not None for f in ("provider", "repo_full_name", "repo_url")):
        data["repo_url"] = check_repository_address(
            data.get("provider") or integration.provider,
            data.get("repo_full_name") or integration.repo_full_name,
            data.get("repo_url") or integration.repo_url,
        )
    old_provider, old_name, old_url = integration.provider, integration.repo_full_name, integration.repo_url
    for field in ("provider", "repo_full_name", "repo_url", "scope", "is_active"):
        if data.get(field) is not None:
            setattr(integration, field, data[field])
    if (integration.provider, integration.repo_full_name, integration.repo_url) == (old_provider, old_name, old_url):
        return _ADDRESS_SAME
    if confirms_rename(integration, old_provider, old_url):
        integration.reported_repo_name = None
        return _ADDRESS_SAME
    # Another address: what deliveries told about the old one no longer holds.
    integration.external_repo_id = integration.external_repo_named_at = None
    integration.external_repo_private = None
    same_repository = integration.provider == old_provider and integration.repo_full_name.lower() == old_name.lower()
    if not same_repository:
        integration.reported_repo_name = None
        return _ADDRESS_REPOSITORY
    same_host = mirror_host(old_provider, old_url) == mirror_host(integration.provider, integration.repo_url)
    return _ADDRESS_URL if same_host else _ADDRESS_HOST


async def _drop_waiting_deliveries(session: AsyncSession, integration_id: int, change: str) -> None:
    """Ignore the deliveries still waiting and drop their payloads: all of them for another repository.

    A new URL of the same repository ends only the issue mirror's deliveries,
    whose links are built from the address; pushes and the rest still hold.
    On the same host the forge's ids stay what they are: deletions wait on, and
    what earlier ones named is kept.
    """
    from specivo.models.repository import MIRROR_EVENTS
    from specivo.services.issue_mirror.deletions import forget_given_up, is_no_deletion
    from specivo.services.issue_mirror.intake import REASON_OTHER_REPOSITORY
    from specivo.services.repository_delivery_retry import drop_waiting

    dropped = await drop_waiting(
        session,
        integration_id,
        "The repository address changed before this delivery was processed.",
        REASON_OTHER_REPOSITORY,
        events=None if change == _ADDRESS_REPOSITORY else MIRROR_EVENTS,
        only=is_no_deletion() if change == _ADDRESS_URL else None,
    )
    if change != _ADDRESS_URL:
        await forget_given_up(session, integration_id)
    if dropped:
        logger.info(
            "Repository integration %s: %s waiting deliveries dropped on an address change", integration_id, dropped
        )


class RepositoryIntegrationService:
    """Stateless service for repository integrations.

    Merge automation and issue mirroring run as ``$git`` with real project
    roles, one per switch (``repository_git_membership``). Saving an enabled
    ``issue_mirror`` block runs its database checks once ``$git`` holds its
    role, and writes an audit row when mirroring is turned on, off, or
    changed (``issue_mirror.settings``).
    """

    async def _validate_settings(self, session: AsyncSession, settings: RepositorySettings) -> None:
        for name in ("fixing_status_id", "merge_status_id"):
            status_id = getattr(settings, name)
            if status_id is not None and await session.get(IssueStatus, status_id) is None:
                raise ValidationError(f"Status {status_id} does not exist", field=f"settings.{name}")

    async def _sync_git_membership(
        self,
        session: AsyncSession,
        project_id: int,
        role_id: int | None,
        *,
        actor: User,
        request: Request | None = None,
    ) -> User:
        """``$git``'s roles for the project's switches (``repository_git_membership.sync``); returns ``$git``."""
        return await git_membership.sync(session, project_id, role_id, actor=actor, request=request)

    async def git_role_id(self, session: AsyncSession, project_id: int) -> int | None:
        return await git_role_id(session, project_id)

    async def _flush_unique(self, session: AsyncSession) -> None:
        """Flush in a savepoint so a duplicate repository is a 409, not a broken transaction."""
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:
            if "uq_repository_integrations_project_provider_repo" in str(exc.orig):
                raise RepositoryAlreadyConnectedError() from None
            raise

    async def create(
        self,
        session: AsyncSession,
        project_id: int,
        data: RepositoryIntegrationCreate,
        actor: User,
        request: Request | None = None,
    ) -> tuple[RepositoryIntegration, str]:
        """Connect a repository; returns the integration and its secret in clear."""
        repo_url = check_repository_address(data.provider, data.repo_full_name, data.repo_url)
        mirror_settings.provider_check(data.provider, data.settings)
        await self._validate_settings(session, data.settings)
        raw_secret = generate_secret()
        integration = RepositoryIntegration(
            project_id=project_id,
            provider=data.provider,
            repo_full_name=data.repo_full_name,
            repo_url=repo_url,
            secret_encrypted=secret_box.encrypt(raw_secret, REPO_INTEGRATION_SECRET_PURPOSE),
            scope=data.scope,
            settings=data.settings.model_dump(),
            is_active=True,
            created_by_id=actor.id,
        )
        session.add(integration)
        await self._flush_unique(session)
        block = data.settings.issue_mirror
        if data.settings.merge_automation_enabled or (block is not None and block.enabled):
            git = await self._sync_git_membership(
                session, project_id, data.automation_role_id, actor=actor, request=request
            )
            await self._after_mirror_save(session, integration, None, block, git, actor=actor, request=request)
        elif block is not None:
            # Stored switched off: it still names only people the saver may see.
            from specivo.services.issue_mirror.settings_checks import check_named_people

            await check_named_people(session, block, actor)
        await session.refresh(integration)
        logger.info("Repository integration %d created for project %d (%s)", integration.id, project_id, data.provider)
        return integration, raw_secret

    async def list_for_project(self, session: AsyncSession, project_id: int) -> list[RepositoryIntegration]:
        stmt = (
            select(RepositoryIntegration)
            .where(RepositoryIntegration.project_id == project_id)
            .order_by(RepositoryIntegration.created_at.desc(), RepositoryIntegration.id.desc())
        )
        return list((await session.execute(stmt)).scalars().all())

    async def get(self, session: AsyncSession, integration_id: int, project_id: int) -> RepositoryIntegration:
        """One integration of the project; NotFoundError for another project's."""
        stmt = select(RepositoryIntegration).where(
            RepositoryIntegration.id == integration_id, RepositoryIntegration.project_id == project_id
        )
        integration = (await session.execute(stmt)).scalar_one_or_none()
        if integration is None:
            raise NotFoundError("Repository integration not found")
        return integration

    async def update(
        self,
        session: AsyncSession,
        integration_id: int,
        project_id: int,
        data: dict[str, Any],
        *,
        actor: User,
        request: Request | None = None,
    ) -> tuple[RepositoryIntegration, str | None]:
        """Apply a partial update (``RepositoryIntegrationUpdate`` fields that were set).

        Returns the integration and, when the provider changed, its new secret
        in clear (else None).

        The actor becomes the integration's ``created_by``: whoever last
        configured it is the one whose rights bound its subproject scope, so
        editing an administrator's integration never borrows their rights.

        Provider, repository and URL are checked together whenever one of them
        is sent. A provider change moves the hook URL (it names the provider,
        so the old one answers 404 at once), rotates the secret and writes a
        ``repository_provider_changed`` audit row. Commits and pull requests
        already linked stay; deliveries and pull requests keep the provider
        they came from.

        With ``settings_version`` nothing is saved when the settings are not
        the ones the caller read (``repository_settings_version``).
        """
        integration = await self.get(session, integration_id, project_id)
        if data.get("settings_version") is not None:
            await check_settings_version(session, integration, data["settings_version"])
        if data.get("confirm_reported_name") is not None:
            data.update(await confirm_reported_name(session, integration, data["confirm_reported_name"]))
        integration.created_by_id = actor.id
        old_provider, old_repository = integration.provider, integration.repo_full_name
        address_change = _apply_address(integration, data)
        raw_secret: str | None = None
        if integration.provider != old_provider:
            raw_secret = generate_secret()
            integration.secret_encrypted = secret_box.encrypt(raw_secret, REPO_INTEGRATION_SECRET_PURPOSE)
            integration.replay_key_encrypted = None
        old_block = mirror_settings.mirror_settings(integration)
        new_block = old_block
        if data.get("settings") is not None:
            settings = RepositorySettings.model_validate(
                mirror_settings.merged_settings(integration.settings, data["settings"])
            )
            mirror_settings.provider_check(integration.provider, settings)
            await self._validate_settings(session, settings)
            integration.settings = settings.model_dump()
            new_block = settings.issue_mirror
        elif data.get("provider") is not None and new_block is not None:
            mirror_settings.provider_check(integration.provider, RepositorySettings(issue_mirror=new_block))
        await self._flush_unique(session)
        if address_change is not None:
            await _drop_waiting_deliveries(session, integration.id, address_change)
        if address_change == _ADDRESS_REPOSITORY:
            await mirror_settings.restart(session, integration)
        if data.get("settings") is not None or data.get("automation_role_id") is not None:
            git = await self._sync_git_membership(
                session, project_id, data.get("automation_role_id"), actor=actor, request=request
            )
            await self._after_mirror_save(session, integration, old_block, new_block, git, actor=actor, request=request)
        if raw_secret is not None:
            await self._audit_provider_change(
                session, integration, old_provider, old_repository, actor=actor, request=request
            )
            logger.info(
                "Repository integration %d moved from %s to %s; secret rotated",
                integration.id,
                old_provider,
                integration.provider,
            )
        await session.refresh(integration)
        return integration, raw_secret

    async def _after_mirror_save(
        self,
        session: AsyncSession,
        integration: RepositoryIntegration,
        old: IssueMirrorSettings | None,
        new: IssueMirrorSettings | None,
        git: User,
        *,
        actor: User,
        request: Request | None,
    ) -> None:
        """The checks of a saved block, then its audit row (``issue_mirror.settings``).

        A changed block names only people the saver may see, on or off; an
        enabled one also passes the database checks of ``check_on_save``.
        """
        if new is not None and new != old:
            from specivo.services.issue_mirror.settings_checks import check_named_people

            await check_named_people(session, new, actor, before=old)
        if new is not None and new.enabled:
            from specivo.models.project import Project

            project = await session.get(Project, integration.project_id)
            if project is None:  # pragma: no cover - the route found the project
                raise NotFoundError("Project not found")
            await mirror_settings.check_on_save(session, integration, project, new, before=old, actor=actor, git=git)
        mirror_settings.mark_turned_on(integration, old, new)
        await session.flush()
        await mirror_settings.audit_change(session, integration, old, new, actor=actor, request=request)

    async def _audit_provider_change(
        self,
        session: AsyncSession,
        integration: RepositoryIntegration,
        old_provider: str,
        old_repository: str,
        *,
        actor: User,
        request: Request | None,
    ) -> None:
        """The audit row of a provider change; a failed audit never fails the change."""
        from specivo.services.security_audit_service import SecurityAuditService

        try:
            await SecurityAuditService().log_repository_provider_change(
                session,
                user_id=actor.id,
                project_id=integration.project_id,
                integration_id=integration.id,
                old_provider=old_provider,
                new_provider=integration.provider,
                old_repository=old_repository,
                new_repository=integration.repo_full_name,
                request=request,
            )
        except Exception:
            logger.warning("Audit of the provider change of integration %d failed", integration.id, exc_info=True)

    async def rotate_secret(
        self, session: AsyncSession, integration_id: int, project_id: int, *, actor: User
    ) -> tuple[RepositoryIntegration, str]:
        """Replace the secret; the old one stops working at once.

        The actor, who now holds the secret, becomes ``created_by`` (see ``update``).
        """
        integration = await self.get(session, integration_id, project_id)
        integration.created_by_id = actor.id
        raw_secret = generate_secret()
        integration.secret_encrypted = secret_box.encrypt(raw_secret, REPO_INTEGRATION_SECRET_PURPOSE)
        # Whoever held the old secret could have sent a ping naming another repository id.
        integration.external_repo_id = integration.external_repo_named_at = None
        await session.flush()
        await session.refresh(integration)
        logger.info("Repository integration %d secret rotated", integration.id)
        return integration, raw_secret

    async def delete(
        self,
        session: AsyncSession,
        integration_id: int,
        project_id: int,
        *,
        actor: User,
        request: Request | None = None,
    ) -> None:
        """Disconnect: the integration, its deliveries and its commits go; journals stay as history.

        Mirroring that was on ends with an ``issue_mirror_disabled`` audit row.
        """
        integration = await self.get(session, integration_id, project_id)
        if mirror_settings.mirroring_enabled(integration):
            await mirror_settings.audit_turned_off(session, integration, actor=actor, request=request, deleted=True)
        await session.delete(integration)
        await session.flush()
        await self._sync_git_membership(session, project_id, None, actor=actor, request=request)

    async def list_deliveries(
        self,
        session: AsyncSession,
        integration: RepositoryIntegration,
        offset: int = 0,
        limit: int = 25,
    ) -> tuple[list[RepositoryDelivery], int]:
        """The integration's deliveries, newest first, and their total count."""
        base = select(RepositoryDelivery).where(RepositoryDelivery.integration_id == integration.id)
        total = await session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await session.execute(
            base.order_by(RepositoryDelivery.received_at.desc(), RepositoryDelivery.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(rows.scalars().all()), int(total or 0)


async def commits_for_issue(session: AsyncSession, issue_id: int, limit: int) -> tuple[list[RepositoryCommit], int]:
    """The commits linked to an issue, newest first, at most *limit*, and how many there are.

    The caller has already checked that the user may see the issue.
    """
    base = (
        select(RepositoryCommit)
        .join(IssueCommitLink, IssueCommitLink.commit_id == RepositoryCommit.id)
        .where(IssueCommitLink.issue_id == issue_id)
    )
    total = await session.scalar(select(func.count()).select_from(base.subquery()))
    rows = await session.execute(
        base.order_by(
            RepositoryCommit.committed_at.desc().nulls_last(),
            RepositoryCommit.created_at.desc(),
            RepositoryCommit.id.desc(),
        ).limit(limit)
    )
    return list(rows.scalars().all()), int(total or 0)


def branch_url(provider: str, repo_url: str, branch: str) -> str | None:
    """The forge's web page for *branch*, or None when the repository URL is not a web URL."""
    if not repo_url.startswith(("https://", "http://")):
        return None
    path = {"github": "tree", "gitlab": "-/tree", "gitea": "src/branch", "forgejo": "src/branch"}.get(provider)
    if path is None:
        return None
    return f"{repo_url.rstrip('/')}/{path}/{quote(branch, safe='/')}"


@dataclass
class _DevelopmentRows:
    """What :func:`development_for_issue` reads for one issue, before it is shaped for output."""

    commits: list[RepositoryCommit]
    commit_total: int
    pull_requests: list[Any]  # (PullRequest, closing)
    pull_request_count: int
    reviews: list[Any]  # (PullRequestReview, PullRequest)
    ci_runs: list[Any]
    ci_count: int
    deployments: list[Any]
    deployment_count: int
    releases: list[Any]  # (RepositoryRelease, source, version_id, version_name)
    counts: dict[str, int]  # every kind's total (``repository_activity.kind_counts``)

    def integration_ids(self) -> set[int]:
        ids = {c.integration_id for c in self.commits}
        ids |= {pr.integration_id for pr, _closing in self.pull_requests}
        ids |= {pr.integration_id for _review, pr in self.reviews}
        ids |= {r.integration_id for r in self.ci_runs} | {d.integration_id for d in self.deployments}
        ids |= {r.integration_id for r, *_rest in self.releases}
        return ids


async def _development_rows(session: AsyncSession, issue_id: int) -> _DevelopmentRows:
    """The commits, pull requests, reviews, CI runs, deployments and releases of *issue_id* (see the caller)."""
    from specivo.core.constants import (
        DEVELOPMENT_ACTIVITY_PER_ISSUE,
        DEVELOPMENT_COMMIT_LIMIT,
        DEVELOPMENT_PULL_REQUEST_LIMIT,
    )
    from specivo.models.repository import CiRun, Deployment, PullRequestReview
    from specivo.services import repository_activity as activity

    counts = await activity.kind_counts(session, issue_id)
    commits = (
        list(
            (
                await session.execute(
                    select(RepositoryCommit)
                    .join(IssueCommitLink, IssueCommitLink.commit_id == RepositoryCommit.id)
                    .where(IssueCommitLink.issue_id == issue_id)
                    .order_by(
                        RepositoryCommit.committed_at.desc().nulls_last(),
                        RepositoryCommit.created_at.desc(),
                        RepositoryCommit.id.desc(),
                    )
                    .limit(DEVELOPMENT_COMMIT_LIMIT)
                )
            ).scalars()
        )
        if counts["commit"]
        else []
    )
    pr_rows = (
        (
            await session.execute(
                select(PullRequest, IssuePullRequestLink.closing)
                .join(IssuePullRequestLink, IssuePullRequestLink.pull_request_id == PullRequest.id)
                .where(IssuePullRequestLink.issue_id == issue_id)
                .order_by(
                    PullRequest.state.in_(("open", "draft")).desc(),
                    PullRequest.provider_updated_at.desc().nulls_last(),
                    PullRequest.id.desc(),
                )
                .limit(DEVELOPMENT_PULL_REQUEST_LIMIT)
            )
        ).all()
        if counts["pull_request"]
        else []
    )
    review_rows = (
        (
            await session.execute(
                activity.reviews_query(issue_id).order_by(
                    PullRequestReview.submitted_at.desc(), PullRequestReview.id.desc()
                )
            )
        ).all()
        if counts["review"]
        else []
    )
    ci_rows = (
        list(
            (
                await session.execute(
                    select(CiRun)
                    .where(activity.ci_runs_clause(issue_id))
                    .order_by(CiRun.occurred_at.desc(), CiRun.id.desc())
                    .limit(DEVELOPMENT_ACTIVITY_PER_ISSUE)
                )
            ).scalars()
        )
        if counts["ci"]
        else []
    )
    deploy_rows = (
        list(
            (
                await session.execute(
                    select(Deployment)
                    .where(activity.deployments_clause(issue_id))
                    .order_by(Deployment.occurred_at.desc(), Deployment.id.desc())
                    .limit(DEVELOPMENT_ACTIVITY_PER_ISSUE)
                )
            ).scalars()
        )
        if counts["deployment"]
        else []
    )
    release_rows = (
        (
            await session.execute(
                activity.releases_query(issue_id).order_by(
                    func.coalesce(RepositoryRelease.released_at, RepositoryRelease.occurred_at).desc(),
                    RepositoryRelease.id.desc(),
                )
            )
        ).all()
        if counts["release"]
        else []
    )
    return _DevelopmentRows(
        commits=commits,
        commit_total=counts["commit"],
        pull_requests=list(pr_rows),
        pull_request_count=counts["pull_request"],
        reviews=list(review_rows),
        ci_runs=ci_rows,
        ci_count=counts["ci"],
        deployments=deploy_rows,
        deployment_count=counts["deployment"],
        releases=list(release_rows),
        counts=counts,
    )


async def _integrations_by_id(session: AsyncSession, ids: set[int]) -> dict[int, RepositoryIntegration]:
    if not ids:
        return {}
    rows = await session.execute(select(RepositoryIntegration).where(RepositoryIntegration.id.in_(ids)))
    return {i.id: i for i in rows.scalars()}


def _development_branches(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentBranchOut]:
    """The branches of the pull requests, then of the commits, once each, without a repository's default branch."""
    branches: dict[tuple[int, str], DevelopmentBranchOut] = {}
    named = [(pr.integration_id, pr.source_branch) for pr, _closing in rows.pull_requests]
    named += [(c.integration_id, c.branch) for c in rows.commits]
    for integration_id, name in named:
        integration = integrations[integration_id]
        if not name or name == integration.default_branch or (integration.id, name) in branches:
            continue
        branches[(integration.id, name)] = DevelopmentBranchOut(
            name=name,
            url=branch_url(integration.provider, integration.repo_url, name),
            repository=integration.repo_full_name,
            provider=integration.provider,
        )
    return list(branches.values())


def _development_pull_requests(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentPullRequestOut]:
    return [
        DevelopmentPullRequestOut(
            id=pr.id,
            number=pr.number,
            title=pr.title,
            url=pr.url,
            state=pr.state,
            source_branch=pr.source_branch,
            target_branch=pr.target_branch,
            author_login=pr.author_login,
            merged_at=pr.merged_at,
            closing=closing,
            repository=integrations[pr.integration_id].repo_full_name,
            # The forge the request is on, which stays when the integration's provider changes.
            provider=pr.provider,
        )
        for pr, closing in rows.pull_requests
    ]


def _development_commits(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentCommitOut]:
    out = []
    for c in rows.commits:
        integration = integrations[c.integration_id]
        out.append(
            DevelopmentCommitOut(
                id=c.id,
                sha=c.sha,
                short_sha=c.short_sha,
                first_line=c.first_line,
                url=c.url,
                branch=c.branch,
                branch_url=branch_url(integration.provider, integration.repo_url, c.branch) if c.branch else None,
                author_name=c.author_name,
                committed_at=c.committed_at,
                repository=integration.repo_full_name,
                provider=integration.provider,
            )
        )
    return out


def _development_reviews(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentReviewOut]:
    return [
        DevelopmentReviewOut(
            pull_request_id=pr.id,
            pull_request_number=pr.number,
            reviewer_login=review.reviewer_login,
            state=review.state,
            submitted_at=review.submitted_at,
            url=review.url or pr.url,
            repository=integrations[pr.integration_id].repo_full_name,
            provider=pr.provider,
        )
        for review, pr in rows.reviews
    ]


def _development_ci_runs(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentCiRunOut]:
    return [
        DevelopmentCiRunOut(
            id=r.id,
            run_type=r.run_type,
            name=r.name,
            status=r.status,
            head_sha=r.head_sha,
            branch=r.branch,
            pull_request_number=r.pull_request_number,
            url=r.url,
            attempt=r.attempt,
            started_at=r.started_at,
            completed_at=r.completed_at,
            occurred_at=r.occurred_at,
            repository=integrations[r.integration_id].repo_full_name,
            provider=r.provider,
        )
        for r in rows.ci_runs
    ]


def _development_deployments(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentDeploymentOut]:
    from specivo.hooks import development as dev

    def _env_type(d: Any) -> str | None:
        overrides = (integrations[d.integration_id].settings or {}).get("environment_types")
        return dev.environment_type(d.environment, overrides if isinstance(overrides, dict) else None)

    return [
        DevelopmentDeploymentOut(
            id=d.id,
            environment=d.environment,
            environment_type=_env_type(d),
            status=d.status,
            sha=d.sha,
            ref=d.ref,
            url=d.url,
            deployed_at=d.deployed_at,
            occurred_at=d.occurred_at,
            repository=integrations[d.integration_id].repo_full_name,
            provider=d.provider,
        )
        for d in rows.deployments
    ]


def _development_releases(
    rows: _DevelopmentRows, integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentReleaseOut]:
    return [
        DevelopmentReleaseOut(
            id=r.id,
            tag_name=r.tag_name,
            name=r.name,
            is_release=r.is_release,
            sha=r.sha,
            url=r.url,
            released_at=r.released_at,
            occurred_at=r.occurred_at,
            source=source,
            version_id=version_id,
            version_name=version_name,
            repository=integrations[r.integration_id].repo_full_name,
            provider=r.provider,
        )
        for r, source, version_id, version_name in rows.releases
    ]


def _latest_environments(deployments: list[DevelopmentDeploymentOut]) -> list[DevelopmentEnvironmentOut]:
    """The newest deployed deployment per environment type, production first and untyped last."""
    from specivo.hooks import development as dev

    latest_env: dict[str | None, DevelopmentEnvironmentOut] = {}
    for d in deployments:
        if d.deployed_at is None:
            continue
        current = latest_env.get(d.environment_type)
        if current is None or d.deployed_at > current.deployed_at:
            latest_env[d.environment_type] = DevelopmentEnvironmentOut(
                environment_type=d.environment_type,
                environment=d.environment,
                deployed_at=d.deployed_at,
                url=d.url,
                repository=d.repository,
                provider=d.provider,
            )
    env_order: dict[str | None, int] = {t: i for i, t in enumerate((*reversed(dev.ENVIRONMENT_TYPES), None))}
    return sorted(latest_env.values(), key=lambda e: env_order[e.environment_type])


def _development_summary(
    rows: _DevelopmentRows,
    integrations: dict[int, RepositoryIntegration],
    reviews: list[DevelopmentReviewOut],
    deployments: list[DevelopmentDeploymentOut],
    releases: list[DevelopmentReleaseOut],
) -> DevelopmentSummaryOut:
    from specivo.hooks import development as dev

    return DevelopmentSummaryOut(
        counts={
            "commit": rows.commit_total,
            "pull_request": rows.pull_request_count,
            "review": len(reviews),
            "ci": rows.ci_count,
            "deployment": rows.deployment_count,
            "release": len(releases),
        },
        pull_requests=dev.combined_pull_request_state(pr.state for pr, _closing in rows.pull_requests),
        reviews=dev.combined_review_state(r.state for r in reviews),
        ci=dev.combined_ci_state(
            dev.CiLatest(
                (r.integration_id, r.run_type, r.name),
                r.status,
                dev.ci_order_key(r.attempt, r.provider_updated_at or r.occurred_at, r.status),
            )
            for r in rows.ci_runs
        ),
        deployments=_latest_environments(deployments),
        # The first release the issue made it into comes first.
        released_in=sorted(releases, key=lambda r: (r.released_at or r.occurred_at, r.id)),
        repositories=[
            DevelopmentRepositoryOut(name=i.repo_full_name, url=i.repo_url, provider=i.provider)
            for i in sorted(integrations.values(), key=lambda i: i.repo_full_name.lower())
        ],
    )


def _timeline_items(
    timeline_rows: Sequence[Any], integrations: dict[int, RepositoryIntegration]
) -> list[DevelopmentTimelineItemOut]:
    return [
        DevelopmentTimelineItemOut(
            kind=row.kind,
            id=row.id,
            occurred_at=row.occurred_at,
            title=row.title,
            state=row.state,
            url=row.url,
            repository=integrations[row.integration_id].repo_full_name,
            provider=row.provider or integrations[row.integration_id].provider,
            sha=row.sha,
            branch=row.branch,
            number=row.number,
            actor=row.actor,
        )
        for row in timeline_rows
    ]


async def development_for_issue(
    session: AsyncSession,
    issue_id: int,
    *,
    kinds: Sequence[str] | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> IssueDevelopmentOut:
    """Everything developed for an issue: commits, pull requests, branches, reviews, CI, deployments, releases.

    Commits newest first (at most ``DEVELOPMENT_COMMIT_LIMIT``, with the
    total), pull requests open first then newest, and the branches of both
    except each repository's default branch. Reviews, CI runs, deployments and
    releases (newest first; CI runs and deployments at most
    ``DEVELOPMENT_ACTIVITY_PER_ISSUE``), a ``summary`` with counts and combined
    statuses, and the ``timeline`` of *kinds* (all when None) paged by
    *offset* and *limit*. The caller has already checked that the user may
    see the issue: anyone who may sees all of it, and nobody else any of it.
    """
    from specivo.core.constants import DEVELOPMENT_TIMELINE_DEFAULT_LIMIT
    from specivo.services import repository_activity as activity

    rows = await _development_rows(session, issue_id)
    selected_kinds = [k for k in DEVELOPMENT_KINDS if kinds is None or k in kinds]
    page_limit = limit if limit is not None else DEVELOPMENT_TIMELINE_DEFAULT_LIMIT
    # The summary has read every kind already, and all of it for most issues:
    # the timeline reuses those rows and the counts instead of reading again.
    loaded = {
        "commit": [activity.commit_row(c) for c in rows.commits],
        "pull_request": [activity.pull_request_row(pr) for pr, _closing in rows.pull_requests],
        "review": [activity.review_row(review, pr) for review, pr in rows.reviews],
        "ci": [activity.ci_row(run) for run in rows.ci_runs],
        "deployment": [activity.deployment_row(d) for d in rows.deployments],
        "release": [activity.release_row(release) for release, *_rest in rows.releases],
    }
    timeline_total, timeline_rows = await activity.timeline(
        session, issue_id, selected_kinds, offset, page_limit, counts=rows.counts, loaded=loaded
    )
    integration_ids = rows.integration_ids() | {row.integration_id for row in timeline_rows}
    integrations = await _integrations_by_id(session, integration_ids)

    reviews = _development_reviews(rows, integrations)
    deployments = _development_deployments(rows, integrations)
    releases = _development_releases(rows, integrations)
    return IssueDevelopmentOut(
        commit_count=rows.commit_total,
        commits=_development_commits(rows, integrations),
        pull_requests=_development_pull_requests(rows, integrations),
        branches=_development_branches(rows, integrations),
        reviews=reviews,
        ci_runs=_development_ci_runs(rows, integrations),
        deployments=deployments,
        releases=releases,
        summary=_development_summary(rows, integrations, reviews, deployments, releases),
        timeline=PaginatedResponse[DevelopmentTimelineItemOut](
            total_count=timeline_total,
            offset=offset,
            limit=page_limit,
            items=_timeline_items(timeline_rows, integrations),
        ),
    )
