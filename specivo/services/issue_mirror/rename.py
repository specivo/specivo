"""Follow a repository renamed (or moved to another owner) on the forge.

A connected repository is recognised by the forge's id, so its deliveries are
accepted under a new name (``repository_delivery_intake.other_repository``).
Before such a delivery is processed the integration notes the new name
(``reported_repo_name``) and the issues it mirrors get their new address;
``issue_source_refs`` gets the new ``owner/repo#8`` and keeps the old one as an
alias.

The new name is only the sender's word. ``repo_full_name`` stays what a manager
entered until a manager saves the new one (:func:`confirms_rename`), and only
that name lets an integration take over links (``work`` module docstring).

Deliveries can arrive late. Only one whose ``repository.updated_at`` is newer
than the latest delivery that used the current name
(``external_repo_named_at``) reports anything, so an old name never returns.

When another connection of the project already has the new name, nothing is
noted and the integration goes on working by id; the delivery log says so.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import Text, case, cast, func, literal, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.hooks.providers import get_provider, provider_label
from specivo.hooks.providers.base import repository_id, repository_private, repository_updated_at
from specivo.hooks.repo_url import is_repo_full_name, renamed_url
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.issue_source_ref import IssueSourceRef
from specivo.models.repository import RepositoryIntegration
from specivo.services.issue_mirror.text import mirror_host
from specivo.services.issue_mirror.work import in_project, open_to_everybody

logger = logging.getLogger(__name__)


def reported_url(integration: RepositoryIntegration) -> str | None:
    """The web address of the repository under the name the forge reported; None while there is none."""
    name = integration.reported_repo_name
    return None if name is None else renamed_url(integration.repo_url, integration.repo_full_name, name)


def confirms_rename(integration: RepositoryIntegration, old_provider: str, old_url: str) -> bool:
    """Whether the address just set on *integration* is its old one under the name the forge reported."""
    return (
        integration.provider == old_provider
        and integration.repo_full_name.lower() == (integration.reported_repo_name or "").lower()
        and mirror_host(integration.provider, integration.repo_url) == mirror_host(old_provider, old_url)
    )


async def follow_rename(
    session: AsyncSession, integration: RepositoryIntegration, payload: dict[str, Any]
) -> str | None:
    """Note the name the payload uses for *integration*'s repository; what to add to the delivery log, or None."""
    new_name = _new_name(integration, payload)
    named_at = repository_updated_at(payload)
    if new_name is None or named_at is None:
        return None
    if integration.external_repo_named_at is not None and named_at <= integration.external_repo_named_at:
        return None
    if await _is_connected(session, integration, new_name):
        logger.warning("Repository %d was renamed to a name another connection of its project has", integration.id)
        return f"The repository is now called {new_name}, which another connection of this project already has."
    old_name, configured = integration.current_repo_name, integration.repo_full_name
    stmt = (
        update(RepositoryIntegration)
        .where(
            RepositoryIntegration.id == integration.id,
            RepositoryIntegration.repo_full_name == configured,
            RepositoryIntegration.reported_repo_name.is_not_distinct_from(integration.reported_repo_name),
            or_(
                RepositoryIntegration.external_repo_named_at.is_(None),
                RepositoryIntegration.external_repo_named_at < named_at,
            ),
        )
        .values(
            reported_repo_name=None if new_name.lower() == configured.lower() else new_name,
            external_repo_named_at=named_at,
        )
        .returning(RepositoryIntegration.id)
        .execution_options(synchronize_session=False)
    )
    # A lock held elsewhere becomes a retry, not a hung worker; ordinary deliveries never get here.
    await session.execute(text("SELECT set_config('lock_timeout', '10s', true)"))
    renamed = (await session.execute(stmt)).scalar_one_or_none()
    await session.refresh(integration)
    if renamed is None:
        # Another delivery followed it a moment ago, or someone changed the address.
        return None
    private = repository_private(payload)
    if private is None:
        private = integration.external_repo_private
    await _rename_links(session, integration, old_name, private=bool(private))
    logger.info("Repository %d renamed on the forge: %s is now %s", integration.id, old_name, new_name)
    confirm = "" if integration.reported_repo_name is None else " Save the new name in its settings to confirm it."
    return f"The repository was renamed from {old_name} to {new_name}.{confirm}"


async def _is_connected(session: AsyncSession, integration: RepositoryIntegration, name: str) -> bool:
    """Whether another connection of the project was entered for the repository *name*."""
    other = await session.scalar(
        select(RepositoryIntegration.id).where(
            RepositoryIntegration.project_id == integration.project_id,
            RepositoryIntegration.provider == integration.provider,
            func.lower(RepositoryIntegration.repo_full_name) == name.lower(),
            RepositoryIntegration.id != integration.id,
        )
    )
    return other is not None


def _new_name(integration: RepositoryIntegration, payload: dict[str, Any]) -> str | None:
    """The payload's repository name when it is the connected repository, by id, under another name."""
    known_id = integration.external_repo_id
    if known_id is None or repository_id(payload) != known_id:
        return None
    name = get_provider(integration.provider).repo_full_name(payload)
    if name is None or name.lower() == integration.current_repo_name.lower() or not is_repo_full_name(name):
        return None
    # Only GitLab nests groups.
    return name if integration.provider == "gitlab" or name.count("/") == 1 else None


async def _rename_links(
    session: AsyncSession, integration: RepositoryIntegration, old_name: str, *, private: bool
) -> None:
    """The mirrored issues of the repository under its new name, in three statements whatever their number.

    Issues open to everybody do not learn the new name of a *private* repository,
    and issues moved to another project are left alone.
    """
    host = mirror_host(integration.provider, integration.repo_url)
    if host is None:  # pragma: no cover - the address was built from one that has a host
        return
    name, provider = integration.current_repo_name, integration.provider
    number = cast(MirroredIssue.external_number, Text)
    links = (
        MirroredIssue.integration_id == integration.id,
        MirroredIssue.host == host,
        func.lower(MirroredIssue.repo_full_name) == old_name.lower(),
        ~open_to_everybody(MirroredIssue.issue_id) if private else true(),
        or_(MirroredIssue.issue_id.is_(None), in_project(MirroredIssue.issue_id, integration.project_id)),
    )
    new_ref = literal(f"{name}#", Text).concat(number)
    refs = select(
        MirroredIssue.issue_id,
        literal(provider),
        new_ref,
        literal(f"{provider_label(provider)} {name}#", Text).concat(number),
        literal(True),
    ).where(*links, MirroredIssue.issue_id.is_not(None))
    # The old numbers become aliases before the rows lose the old name.
    old_refs = select(MirroredIssue.issue_id, literal(f"{old_name}#", Text).concat(number).label("ref")).where(
        *links, MirroredIssue.issue_id.is_not(None)
    )
    old = old_refs.subquery()
    await session.execute(
        update(IssueSourceRef)
        .where(
            IssueSourceRef.issue_id == old.c.issue_id,
            IssueSourceRef.source_system == provider,
            func.lower(IssueSourceRef.ref) == func.lower(old.c.ref),
        )
        .values(is_primary=False)
        .execution_options(synchronize_session=False)
    )
    insert = pg_insert(IssueSourceRef).from_select(["issue_id", "source_system", "ref", "label", "is_primary"], refs)
    await session.execute(
        insert.on_conflict_do_update(constraint="uq_issue_source_refs_issue_system_ref", set_={"is_primary": True})
    )
    await session.execute(
        update(MirroredIssue)
        .where(*links)
        .values(
            repo_full_name=name,
            # A deleted issue's link has no address, and gets none.
            external_url=case(
                (
                    MirroredIssue.external_url.is_not(None),
                    literal(f"https://{host}/{name}/issues/", Text).concat(number),
                )
            ),
        )
        .execution_options(synchronize_session=False)
    )
