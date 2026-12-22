"""A recording's technical metadata as ffprobe read it: what the media worker returns and the API shows.

Every field is bounded, and no field holds free text: the data comes from a
native parser run on an uploaded file, and travels through the broker from
the isolated media worker to the task that stores it, which validates it
again with these models. A media worker taken over through a decoder bug can
read every recording (they are all mounted, read-only) and its result is its
only way out, to the readers of the meeting it probed. So strings are fixed
codes or names from the allow-lists here (anything else ffprobe reports is
``other``, or dropped), a version matches a short pattern, and the rest are
bounded integers. What remains is a few hundred bits per probe in those
integers; see "Recording metadata" in the configuration guide.
No imports from the rest of the application: the media worker loads this.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

ProbeStatus = Literal["pending", "ok", "failed", "unavailable"]
Playable = Literal["yes", "no", "unknown"]
StreamType = Literal["audio", "video", "subtitle", "data", "attachment", "unknown"]
Container = Literal["mp4", "mp3", "ogg", "wav", "webm", "flac", "other"]
#: ffprobe's ``format_name`` for the demuxers it may use (``services.media_probe.DEMUXERS``).
FormatName = Literal["mov,mp4,m4a,3gp,3g2,mj2", "mp3", "ogg", "wav", "matroska,webm", "flac"]
#: Why a probe failed or is unavailable: fixed codes only, never ffprobe's own words.
ProbeError = Literal[
    "ffprobe_not_found",
    "ffprobe_not_runnable",
    "not_isolated",
    "sandbox_unavailable",
    "invalid_name",
    "file_missing",
    "timeout",
    "ffprobe_killed",
    "ffprobe_crashed",
    "ffprobe_failed",
    "file_not_readable",
    "output_too_large",
    "unreadable",
    "invalid_output",
    "no_media_streams",
    "no_audio_stream",
    "probe_error",
    "invalid_result",
]

#: Codec names kept as ffprobe gives them; any other is ``other``.
KNOWN_CODECS: frozenset[str] = frozenset(
    {
        # audio
        "aac", "mp3", "mp2", "opus", "vorbis", "flac", "alac", "ac3", "eac3", "dts", "truehd",
        "pcm_u8", "pcm_s16le", "pcm_s16be", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_f64le",
        "pcm_alaw", "pcm_mulaw", "amr_nb", "amr_wb", "wmav2", "speex", "adpcm_ima_wav", "adpcm_ms",
        # video and pictures
        "h264", "hevc", "av1", "vp8", "vp9", "mpeg4", "mpeg2video", "mjpeg", "png", "theora", "prores", "h263",
        # subtitles
        "mov_text", "webvtt", "subrip", "ass",
        # data
        "bin_data", "timed_id3",
        "other",
    }
)  # fmt: skip
#: Profile names kept as ffprobe gives them; any other is dropped.
KNOWN_PROFILES: frozenset[str] = frozenset(
    {
        "LC", "HE-AAC", "HE-AACv2", "LD", "ELD", "Main", "LTP", "SSR",
        "Baseline", "Constrained Baseline", "Extended", "High", "High 10", "High 4:2:2",
        "High 4:4:4 Predictive", "Main 10", "Main Still Picture", "Rext",
        "Profile 0", "Profile 1", "Profile 2", "Profile 3", "Professional",
        "Simple Profile", "Advanced Simple Profile",
    }
)  # fmt: skip
#: A tool version as ``<tool> -version`` prints it (``7.1.5-0+deb13u1``).
VERSION_PATTERN = r"^[0-9A-Za-z][0-9A-Za-z.+~:_-]{0,39}$"
#: A creation time as the media worker writes it: ISO 8601 in UTC.
CREATION_TIME_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?\+00:00$"

#: Streams kept (a crafted file may declare thousands).
MAX_STREAMS = 16
#: The longest string kept from ffprobe's output (codec names, profiles, versions).
MAX_TEXT = 40
#: The longest failure reason kept.
MAX_ERROR = 200
#: The longest duration believed: a week.
MAX_DURATION_MS = 7 * 24 * 3600 * 1000
_MAX_INT = 2**31 - 1


def _known(allowed: frozenset[str]):
    def check(value: str | None) -> str | None:
        if value is not None and value not in allowed:
            raise ValueError("not an allow-listed name")
        return value

    return check


Codec = Annotated[str, AfterValidator(_known(KNOWN_CODECS))]
Profile = Annotated[str, AfterValidator(_known(KNOWN_PROFILES))]


class MediaStreamOut(BaseModel):
    """One stream of the file: its type and codec, size (video) or sample rate and channels (audio)."""

    model_config = ConfigDict(extra="forbid")

    type: StreamType = Field(description="audio, video, subtitle, data, attachment or unknown")
    codec: Codec | None = Field(
        default=None, max_length=MAX_TEXT, description="ffprobe's codec name, e.g. aac, h264; other when not listed"
    )
    profile: Profile | None = Field(default=None, max_length=MAX_TEXT)
    bit_rate: int | None = Field(default=None, ge=0, le=_MAX_INT)
    width: int | None = Field(default=None, ge=0, le=65535)
    height: int | None = Field(default=None, ge=0, le=65535)
    attached_pic: bool = Field(default=False, description="A cover picture, not played as video")
    sample_rate: int | None = Field(default=None, ge=0, le=10_000_000)
    channels: int | None = Field(default=None, ge=0, le=1024)


class MediaProbeOut(BaseModel):
    """The normalised subset of ffprobe's output kept for a recording (never the raw dump)."""

    model_config = ConfigDict(extra="forbid")

    container: Container | None = Field(default=None, description="mp3, mp4, ogg, wav, webm, flac or other")
    format_name: FormatName | None = Field(default=None, description="ffprobe's format name")
    bit_rate: int | None = Field(default=None, ge=0, le=_MAX_INT)
    streams: list[MediaStreamOut] = Field(default_factory=list, max_length=MAX_STREAMS)
    creation_time: str | None = Field(
        default=None,
        max_length=40,
        pattern=CREATION_TIME_PATTERN,
        description="When the file says it was recorded (ISO 8601, UTC)",
    )
    ffprobe_version: str | None = Field(default=None, max_length=MAX_TEXT, pattern=VERSION_PATTERN)


class ProbeResult(BaseModel):
    """What one probe found: ``ok`` with the data, ``failed`` with a short reason, or ``unavailable``."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "failed", "unavailable"]
    duration_ms: int | None = Field(default=None, ge=0, le=MAX_DURATION_MS)
    probe: MediaProbeOut | None = None
    playable: Playable = "unknown"
    error: ProbeError | None = None

    @model_validator(mode="after")
    def _data_only_when_ok(self) -> Self:
        if (self.status == "ok") != (self.probe is not None):
            raise ValueError("a probe result holds data exactly when its status is ok")
        if self.status != "ok" and (self.duration_ms is not None or self.playable != "unknown"):
            raise ValueError("a failed or unavailable probe has no duration and no playability")
        return self
