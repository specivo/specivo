"""The version of a connected repository's settings, so a form left open overwrites nothing saved since.

A read gives ``settings_version``; an update that sends it back is refused
(409 ``repository_settings_changed``) when the stored settings are others by
then. It is a fingerprint of the settings alone: deliveries also write to the
row, so its ``updated_at`` would refuse saves nobody interfered with.
"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.repository import RepositoryIntegration
from specivo.schemas.repository import RepositorySettings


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


def settings_version(settings: RepositorySettings) -> str:
    """A short fingerprint of *settings*."""
    text = json.dumps(settings.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


async def check_settings_version(session: AsyncSession, integration: RepositoryIntegration, expected: str) -> None:
    """409 unless the stored settings are the *expected* ones; the row stays locked, so they still are on the write."""
    await session.refresh(integration, with_for_update={"key_share": True})
    if settings_version(RepositorySettings.model_validate(integration.settings or {}, strict=False)) != expected:
        raise RepositorySettingsChangedError
