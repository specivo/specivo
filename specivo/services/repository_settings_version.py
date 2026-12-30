"""The version of a connected repository's settings and address, so a form left open overwrites nothing saved since.

A read gives ``settings_version``; an update that sends it back is refused
(409 ``repository_settings_changed``) when the stored settings are others by
then. It is a fingerprint of what people enter: deliveries also write to the
row, so its ``updated_at`` would refuse saves nobody interfered with.

:func:`confirm_reported_name` does the same for a rename: the name shown to
the person must still be the one the forge reports, or it would connect
another repository.
"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.repository import RepositoryIntegration
from specivo.schemas.repository import RepositorySettings
from specivo.services.issue_mirror.rename import reported_url


class RepositorySettingsChangedError(AppError):
    def __init__(self) -> None:
        super().__init__(
            code="repository_settings_changed",
            message=_(
                "Someone changed the settings of this repository since you opened them. "
                "Nothing was saved: load them again first."
            ),
            status_code=409,
            field="settings_version",
        )


class ReportedNameChangedError(AppError):
    def __init__(self) -> None:
        super().__init__(
            code="repository_name_changed",
            message=_("The forge no longer reports this name. Nothing was saved: load the page again."),
            status_code=409,
            field="confirm_reported_name",
        )


def settings_version(integration: RepositoryIntegration, settings: RepositorySettings) -> str:
    """A short fingerprint of *settings* and of the address and scope of *integration*."""
    address = [integration.provider, integration.repo_full_name, integration.repo_url, integration.scope]
    text = json.dumps([address, settings.model_dump(mode="json")], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


async def check_settings_version(session: AsyncSession, integration: RepositoryIntegration, expected: str) -> None:
    """409 unless the stored settings are the *expected* ones; the row stays locked, so they still are on the write."""
    await session.refresh(integration, with_for_update={"key_share": True})
    settings = RepositorySettings.model_validate(integration.settings or {}, strict=False)
    if settings_version(integration, settings) != expected:
        raise RepositorySettingsChangedError


async def confirm_reported_name(
    session: AsyncSession, integration: RepositoryIntegration, name: str
) -> dict[str, str | None]:
    """The address of *integration* under the name its forge reports; 409 unless that still is *name*."""
    await session.refresh(integration, with_for_update={"key_share": True})
    if integration.reported_repo_name != name:
        raise ReportedNameChangedError
    return {"repo_full_name": name, "repo_url": reported_url(integration)}
