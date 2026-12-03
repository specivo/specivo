"""What the media worker returns for one conversion, and the bounds both sides share.

The result travels from the isolated media worker, through Valkey, to the
task that stores it, which validates it again with this model and trusts
none of it beyond its shape: it checks the converted file itself
(``specivo.services.meeting_media_output``). No imports from the rest of the
application: the media worker loads this.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from specivo.schemas.media_probe import MAX_DURATION_MS, MAX_ERROR

#: The converted file's name in the task's output directory (``<MEDIA_OUTPUT_DIR>/<task id>/``).
OUTPUT_NAME = "audio.ogg"
#: The converted audio: Opus at this bit rate, mono, 48 kHz.
OPUS_BITRATE = 32_000
OPUS_CHANNELS = 1
OPUS_SAMPLE_RATE = 48_000
#: The largest converted file ever accepted, whatever the duration (about 18 h at the bit rate).
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
#: Room for the Ogg and Opus headers and a short recording's overhead.
OUTPUT_OVERHEAD_BYTES = 256 * 1024
#: Variable bit rate: a stretch may take more than the average.
OUTPUT_HEADROOM = 2


def output_limit(duration_ms: int | None) -> int:
    """The largest converted file a recording of *duration_ms* may give (the absolute cap when unknown)."""
    if duration_ms is None:
        return MAX_OUTPUT_BYTES
    seconds = min(duration_ms, MAX_DURATION_MS) / 1000
    expected = int(seconds * OPUS_BITRATE / 8 * OUTPUT_HEADROOM) + OUTPUT_OVERHEAD_BYTES
    return min(expected, MAX_OUTPUT_BYTES)


class ConversionResult(BaseModel):
    """One conversion: ``ok`` with the output's size, ``failed`` with a short reason, or ``unavailable``.

    ``duration_ms`` is the input's duration as the media worker's probe read
    it (a hint for the bounds; the main side measures the output itself).
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "failed", "unavailable"]
    output: Literal["audio.ogg"] | None = None
    output_bytes: int | None = Field(default=None, ge=1, le=MAX_OUTPUT_BYTES)
    duration_ms: int | None = Field(default=None, ge=0, le=MAX_DURATION_MS)
    error: str | None = Field(default=None, max_length=MAX_ERROR)

    @model_validator(mode="after")
    def _output_only_when_ok(self) -> Self:
        ok = self.status == "ok"
        if ok != (self.output is not None and self.output_bytes is not None):
            raise ValueError("a conversion result names its output exactly when its status is ok")
        if ok == (self.error is not None):
            raise ValueError("a failed or unavailable conversion says why, and only then")
        return self
