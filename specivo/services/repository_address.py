"""A repository integration's address: checking provider, repository and URL together, and changing them.

Used by :mod:`specivo.services.repository_service` when an integration is
created or updated. An update that moves the address ends the deliveries
still waiting for the old one.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.hooks.providers import provider_label
from specivo.hooks.repo_url import (
    COMPATIBLE_PROVIDERS,
    KNOWN_HOSTS,
    is_ssh_address,
    parse_repo_address,
    repo_name_in_path,
)
from specivo.models.repository import RepositoryIntegration

logger = logging.getLogger(__name__)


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


#: What an update did to the address (:func:`apply_address`).
ADDRESS_SAME = None
ADDRESS_URL = "url"
ADDRESS_REPOSITORY = "repository"


def apply_address(integration: RepositoryIntegration, data: dict[str, Any]) -> str | None:
    """Set the sent provider, repository, URL, scope and state on *integration*; how the address changed.

    Provider, repository and URL are checked together whenever one is sent.
    :data:`ADDRESS_URL` when only the URL changed (same provider, same
    repository name, case ignored), :data:`ADDRESS_REPOSITORY` when the
    provider or the repository did, None when nothing did.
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
        return ADDRESS_SAME
    # Another address: what deliveries told about the old one no longer holds.
    integration.external_repo_id = None
    integration.external_repo_private = None
    same_repository = integration.provider == old_provider and integration.repo_full_name.lower() == old_name.lower()
    return ADDRESS_URL if same_repository else ADDRESS_REPOSITORY


async def drop_waiting_deliveries(session: AsyncSession, integration_id: int, change: str) -> None:
    """Ignore the deliveries still waiting and drop their payloads: all of them for another repository.

    A new URL of the same repository ends only the ``issues`` deliveries,
    whose links are built from the address; pushes and the rest still hold.
    """
    from specivo.models.repository import ISSUES_EVENT
    from specivo.services.issue_mirror.intake import REASON_OTHER_REPOSITORY
    from specivo.services.repository_delivery_retry import drop_waiting

    dropped = await drop_waiting(
        session,
        integration_id,
        "The repository address changed before this delivery was processed.",
        REASON_OTHER_REPOSITORY,
        event=ISSUES_EVENT if change == ADDRESS_URL else None,
    )
    if dropped:
        logger.info(
            "Repository integration %s: %s waiting deliveries dropped on an address change", integration_id, dropped
        )
