"""The project setting ``speech`` and the bodies of a meeting's speech jobs (``/meetings/{n}/speech/``).

:class:`SpeechProjectSettings` is the validated object stored under
``projects.settings["speech"]``: ``PATCH /projects/{key}/`` with ``speech``
replaces it (what it leaves out takes the defaults below), and a stored
object that no longer validates reads as the defaults
(:meth:`SpeechProjectSettings.from_project_settings`), so nothing leaves the
instance by mistake.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

#: The key of the object in ``projects.settings``.
SPEECH_SETTING = "speech"

_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")

Diarization = Literal["preferred", "off"]
PlaybackCopy = Literal["keep_original", "replace_original"]
JobKind = Literal["transcribe", "convert", "redact"]
JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]
JobResult = Literal["imported", "pending", "expired", "stored", "discarded"]
ImportMode = Literal["replace", "append"]


def _language(value: str) -> str:
    code = value.strip()
    if not _LANGUAGE_RE.fullmatch(code):
        raise ValueError("A language is a code such as th, en or pt-BR")
    return code


class SpeechProjectSettings(BaseModel):
    """Whether, and how, the project's meeting recordings may go to the speech service."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=False, description="The project may send meeting recordings to the service.")
    allow_remote_vendors: bool = Field(
        default=False,
        description=(
            "Needed when the service's processing policy allows remote vendors; ignored while it is local only. "
            "Off, jobs are refused with remote_not_allowed."
        ),
    )
    auto_transcribe: bool = Field(
        default=False,
        description="Start a transcription when a recording is uploaded to a meeting that is not restricted.",
    )
    language: str | list[str] = Field(
        default="auto",
        description='"auto", one language code ("th"), or two working languages with code switching (["th", "en"]).',
    )
    diarization: Diarization = Field(default="preferred", description="preferred or off.")
    playback_copy: PlaybackCopy = Field(
        default="keep_original",
        description=(
            "keep_original: the playback copy becomes the meeting's recording and the original is kept; "
            "replace_original: the original is deleted once the copy is stored."
        ),
    )

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str | list[str]) -> str | list[str]:
        if isinstance(value, str):
            return "auto" if value.strip() == "auto" else _language(value)
        codes = [_language(code) for code in value]
        if len(codes) != 2 or codes[0] == codes[1]:
            raise ValueError("Give two different working languages, or one language, or auto")
        return codes

    @classmethod
    def from_project_settings(cls, settings: Mapping[str, Any] | None) -> SpeechProjectSettings:
        """The stored object, or the defaults (off) when there is none or it no longer validates."""
        raw = (settings or {}).get(SPEECH_SETTING)
        if not isinstance(raw, dict):
            return cls()
        try:
            return cls.model_validate(raw)
        except ValidationError:
            return cls()


class SpeechSubmitIn(BaseModel):
    """``POST .../speech/transcribe/`` and ``.../convert/``."""

    model_config = ConfigDict(extra="forbid")

    confirm_restricted: bool = Field(
        default=False,
        description=(
            "Needed for a restricted meeting, from a browser session only: confirms that its recording goes to "
            "the service named in the refusal's details (service_host, processing)."
        ),
    )


class SpeechJobOut(BaseModel):
    """A job of the meeting, without any transcript text."""

    id: int
    kind: JobKind
    status: JobStatus
    result: JobResult | None = Field(description="What came back: imported, pending (waits for an import), ...")
    error_code: str | None
    error_message: str | None = Field(
        description="The service's error text; null unless the reader holds manage_meetings (it can echo speech)."
    )
    warnings: list[str] = Field(
        description="The service's warnings (a stage skipped, a language uncertain); empty unless the reader holds "
        "manage_meetings."
    )
    models: list[str] = Field(
        description="The models the service's stages named: how the transcript was made; empty unless the reader "
        "holds manage_meetings."
    )
    delivery: Literal["webhook", "poll"] = Field(description="How the result comes back.")
    delivery_note: str | None = Field(
        description="webhook_unavailable: webhook mode is set but no endpoint is registered (the key lacks the "
        "webhooks scope?), so the result is polled. Null unless the reader holds manage_meetings."
    )
    options: dict[str, Any] = Field(description="The settings sent: language, diarization, processing, playback.")
    media_size_bytes: int | None
    media_duration_ms: int | None
    requested_by_id: int | None = Field(
        description="Who asked; null for a reader outside the project (not a member or an administrator)."
    )
    on_behalf_of_id: int | None = Field(description="The person an agent asked for; null as requested_by_id.")
    origin: str
    pending_expires_at: datetime | None = Field(description="When a pending import is dropped.")
    imported_at: datetime | None
    cleanup_status: Literal["pending", "done", "failed"] | None = Field(
        description="Deleting the job and the uploaded recording at the service."
    )
    deletion_receipts: list[str] = Field(description="The service's deletion receipt ids.")
    submitted_at: datetime
    finished_at: datetime | None


class SpeechAvailabilityOut(BaseModel):
    """Whether this meeting's recording may go to the service now, and why not."""

    transcribe: bool
    convert: bool
    reason: str | None = Field(
        description="speech_not_available, speech_not_enabled, remote_not_allowed, no_recording, redacted_meeting, "
        "restricted_meeting (a confirmation or a participant is needed), or null."
    )
    service_host: str | None = Field(
        description="The speech service's host name; null unless the reader holds manage_meetings."
    )
    processing: Literal["local", "remote_allowed"] | None = Field(
        description="The service's processing policy as last checked."
    )
    restricted: bool


class SpeechStatusOut(BaseModel):
    """``GET .../speech/``: what may be done, and the meeting's jobs (newest first)."""

    availability: SpeechAvailabilityOut
    jobs: list[SpeechJobOut]


class SpeechImportIn(BaseModel):
    """``POST .../speech/jobs/{id}/import/``: import a pending transcript."""

    model_config = ConfigDict(extra="forbid")

    mode: ImportMode = Field(default="replace", description="replace the transcript, or append after it.")
    force_links: bool = Field(default=False, description="Confirms that a replace removes linked passages' links.")
    force_redactions: bool = Field(
        default=False,
        description=(
            "Confirms that the import brings redacted text back. Only an instance administrator in a browser "
            "may import over redactions (else 403 transcript_redactions_forbidden); after a purge of a "
            "redaction nobody may (403 transcript_purged_redactions)."
        ),
    )
