"""The settings of meeting media conversion: whether recordings are converted, and how long originals stay.

- **Conversion** (instance, ``meeting_media_conversion`` in the ``settings``
  table): ``audio``, the default, converts every recording to audio-only
  Opus and plays only that copy; ``off`` plays the uploads as they are, with
  the hardened file headers (``specivo.api.v1.attachments.FILE_HEADERS``).
  Only an instance administrator changes it, and every change is audited
  (``meeting_media_settings_changed``).
- **Original retention** (``meeting_media_original_retention_hours``): hours
  after a successful conversion that the original upload is deleted; 0
  deletes it right away. An instance default (same table, audited with the
  conversion setting), and a project override in ``project.settings`` that
  project administrators set (``PATCH /api/v1/projects/{key}/``); null there
  means the instance default.

Switching conversion off stops converting and purging: copies already made
keep being played, purged originals do not come back, and uploads that were
waiting to be converted are played as they are. While it is on, only
converted copies are played, even when no converter is there (``unavailable``). Switching it on converts new
uploads and, through the hourly sweep, every recording that has no copy yet
(``meeting_media_convert.due_for_conversion``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    MEETING_MEDIA_CONVERSION_MODES,
    MEETING_MEDIA_CONVERSION_SETTING,
    MEETING_MEDIA_ORIGINAL_HOURS_DEFAULT,
    MEETING_MEDIA_ORIGINAL_HOURS_MAX,
    MEETING_MEDIA_ORIGINAL_HOURS_SETTING,
)
from specivo.core.exceptions import PermissionDeniedError
from specivo.models.user import User
from specivo.services.api_key_scope import is_global_admin
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.settings_service import SettingsService

ConversionMode = Literal["audio", "off"]

_settings = SettingsService()
_audit = SecurityAuditService()


@dataclass(frozen=True)
class MediaSettings:
    """The instance's conversion mode and its default original retention, in hours."""

    conversion: ConversionMode
    original_retention_hours: int


def _mode(raw: str | None) -> ConversionMode:
    return cast("ConversionMode", raw) if raw in MEETING_MEDIA_CONVERSION_MODES else "audio"


def _hours(raw: object) -> int | None:
    """An hours value as stored (text in ``settings``, a number in ``project.settings``); None when unusable."""
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)  # type: ignore[call-overload]
    except TypeError, ValueError:
        return None
    return value if 0 <= value <= MEETING_MEDIA_ORIGINAL_HOURS_MAX else None


async def media_settings(session: AsyncSession) -> MediaSettings:
    """The instance settings; the defaults (``audio``, 24 h) for anything unset or unusable."""
    stored = await _settings.get_all(session)
    hours = _hours(stored.get(MEETING_MEDIA_ORIGINAL_HOURS_SETTING))
    return MediaSettings(
        conversion=_mode(stored.get(MEETING_MEDIA_CONVERSION_SETTING)),
        original_retention_hours=MEETING_MEDIA_ORIGINAL_HOURS_DEFAULT if hours is None else hours,
    )


async def conversion_on(session: AsyncSession) -> bool:
    """Whether recordings are converted (the instance setting is ``audio``)."""
    return _mode(await _settings.get(session, MEETING_MEDIA_CONVERSION_SETTING)) == "audio"


def project_original_hours(project_settings: dict[str, Any] | None) -> int | None:
    """The project's override of the original retention, in hours; None when it uses the instance default."""
    return _hours((project_settings or {}).get(MEETING_MEDIA_ORIGINAL_HOURS_SETTING))


def original_hours(project_settings: dict[str, Any] | None, instance: MediaSettings) -> int:
    """Hours after conversion that the project's originals are deleted: its override, else the instance default."""
    own = project_original_hours(project_settings)
    return instance.original_retention_hours if own is None else own


async def update_media_settings(
    session: AsyncSession,
    actor: User,
    *,
    conversion: ConversionMode | None = None,
    original_retention_hours: int | None = None,
    request: Request | None = None,
) -> MediaSettings:
    """Change the instance settings (instance administrators only); audited when anything changes."""
    if not is_global_admin(actor):
        raise PermissionDeniedError("Only instance administrators can change meeting media conversion")
    before = await media_settings(session)
    updates: dict[str, str | None] = {}
    changes: dict[str, Any] = {}
    if conversion is not None and conversion != before.conversion:
        updates[MEETING_MEDIA_CONVERSION_SETTING] = conversion
        changes["conversion"] = {"old": before.conversion, "new": conversion}
    if original_retention_hours is not None and original_retention_hours != before.original_retention_hours:
        updates[MEETING_MEDIA_ORIGINAL_HOURS_SETTING] = str(original_retention_hours)
        changes["original_retention_hours"] = {
            "old": before.original_retention_hours,
            "new": original_retention_hours,
        }
    if not updates:
        return before
    await _settings.set_many(session, updates)
    await _audit.log_event(
        session,
        AuditEvent.MEETING_MEDIA_SETTINGS_CHANGED,
        user_id=actor.id,
        resource_type="setting",
        details={"changes": changes},
        request=request,
    )
    return await media_settings(session)


@dataclass(frozen=True)
class ConversionState:
    """Whether conversion runs: ``converting``, ``unavailable`` (with why) or ``off``; the media worker's ffmpeg."""

    status: Literal["converting", "unavailable", "off"]
    unavailable_reason: Literal["no_media_worker", "ffmpeg_not_found"] | None
    ffmpeg_version: str | None
    reported_at: datetime | None


async def conversion_state(settings: MediaSettings) -> ConversionState:
    """What the admin views show: the setting, and the media worker's last report (``media_tools_status``)."""
    from specivo.services.media_tools_status import media_tools_status

    report = await media_tools_status()
    version = report.ffmpeg_version if report is not None else None
    reported = report.reported_at if report is not None else None
    if settings.conversion == "off":
        return ConversionState("off", None, version, reported)
    if report is None:
        return ConversionState("unavailable", "no_media_worker", None, None)
    if not report.ffmpeg_found:
        return ConversionState("unavailable", "ffmpeg_not_found", None, reported)
    return ConversionState("converting", None, version, reported)
