"""A recording's technical metadata as ffprobe read it: what the media worker returns and the API shows.

Every field is bounded: the data comes from a native parser run on an
uploaded file, and travels through the broker from the isolated media worker
to the task that stores it, which validates it again with these models.
No imports from the rest of the application: the media worker loads this.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

ProbeStatus = Literal["pending", "ok", "failed", "unavailable"]
Playable = Literal["yes", "no", "unknown"]

#: Streams kept (a crafted file may declare thousands).
MAX_STREAMS = 16
#: The longest string kept from ffprobe's output (codec names, profiles, versions).
MAX_TEXT = 80
#: The longest failure reason kept.
MAX_ERROR = 200
#: The longest duration believed: a week.
MAX_DURATION_MS = 7 * 24 * 3600 * 1000
_MAX_INT = 2**31 - 1


class MediaStreamOut(BaseModel):
    """One stream of the file: its type and codec, size (video) or sample rate and channels (audio)."""

    model_config = ConfigDict(extra="forbid")

    type: str = Field(max_length=MAX_TEXT, description="audio, video, subtitle, data, ...")
    codec: str | None = Field(default=None, max_length=MAX_TEXT, description="ffprobe's codec name, e.g. aac, h264")
    profile: str | None = Field(default=None, max_length=MAX_TEXT)
    bit_rate: int | None = Field(default=None, ge=0, le=_MAX_INT)
    width: int | None = Field(default=None, ge=0, le=65535)
    height: int | None = Field(default=None, ge=0, le=65535)
    attached_pic: bool = Field(default=False, description="A cover picture, not played as video")
    sample_rate: int | None = Field(default=None, ge=0, le=10_000_000)
    channels: int | None = Field(default=None, ge=0, le=1024)


class MediaProbeOut(BaseModel):
    """The normalised subset of ffprobe's output kept for a recording (never the raw dump)."""

    model_config = ConfigDict(extra="forbid")

    container: str | None = Field(default=None, max_length=MAX_TEXT, description="mp3, mp4, ogg, wav, webm, flac")
    format_name: str | None = Field(default=None, max_length=MAX_TEXT, description="ffprobe's format name")
    bit_rate: int | None = Field(default=None, ge=0, le=_MAX_INT)
    streams: list[MediaStreamOut] = Field(default_factory=list, max_length=MAX_STREAMS)
    creation_time: str | None = Field(
        default=None, max_length=40, description="When the file says it was recorded (ISO 8601, UTC)"
    )
    ffprobe_version: str | None = Field(default=None, max_length=MAX_TEXT)


class ProbeResult(BaseModel):
    """What one probe found: ``ok`` with the data, ``failed`` with a short reason, or ``unavailable``."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "failed", "unavailable"]
    duration_ms: int | None = Field(default=None, ge=0, le=MAX_DURATION_MS)
    probe: MediaProbeOut | None = None
    playable: Playable = "unknown"
    error: str | None = Field(default=None, max_length=MAX_ERROR)

    @model_validator(mode="after")
    def _data_only_when_ok(self) -> Self:
        if (self.status == "ok") != (self.probe is not None):
            raise ValueError("a probe result holds data exactly when its status is ok")
        if self.status != "ok" and (self.duration_ms is not None or self.playable != "unknown"):
            raise ValueError("a failed or unavailable probe has no duration and no playability")
        return self
