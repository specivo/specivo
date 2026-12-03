"""Convert a recording to audio-only Opus in Ogg with ffmpeg, in the isolated media worker.

Pure: no database, no settings beyond :mod:`specivo.core.media_tools`. Runs in
the media worker (``specivo.tasks.media.convert_media_file``), which sees the
recordings read-only and may write only its output directory
(``MEDIA_OUTPUT_DIR``), one subdirectory per task.

- :func:`convert_file` probes the recording first (:func:`~specivo.services.media_probe.probe_file`):
  a file without an audio stream fails as ``no_audio_track`` without running
  ffmpeg, and the duration scales the time limit and the output bound.
- :func:`ffmpeg_command` builds the argument list: no standard input, the
  ``file`` protocol only, the demuxers of the media types an upload may have
  only, the audio decoders only (a video stream is never decoded, not even to
  find its parameters), the first audio stream only (``-map 0:a:0``; video,
  subtitles, data and attachments are dropped), no metadata and no chapters
  (``-map_metadata -1``, bit-exact output without version strings), and the
  output path after ``--``.
- The run gets a wall-clock limit scaled to the duration with a ceiling
  (``FFMPEG_TIMEOUT_SECONDS``), the memory limit, and a file size limit just
  above the output bound (``-fs`` stops ffmpeg cleanly first). A failed run
  leaves nothing behind: the task's directory is removed.

The main side trusts none of this: it checks the converted file itself before
it is stored (``specivo.services.meeting_media_output``).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
from pathlib import Path

from specivo.core.media_tools import ToolLimits, ffmpeg_info, get_media_tool_settings, run_media_tool
from specivo.schemas.media_convert import (
    OPUS_BITRATE,
    OPUS_CHANNELS,
    OPUS_SAMPLE_RATE,
    OUTPUT_NAME,
    ConversionResult,
    output_limit,
)
from specivo.schemas.media_probe import MAX_ERROR
from specivo.services.media_probe import ANALYZE_DURATION_US, DEMUXERS, PROBE_SIZE_BYTES, probe_file

logger = logging.getLogger(__name__)

#: The decoders ffmpeg may open: audio codecs an upload may carry. Nothing else is decoded.
DECODERS = (
    "aac",
    "aac_fixed",
    "mp3",
    "mp3float",
    "mp2",
    "mp2float",
    "opus",
    "libopus",
    "vorbis",
    "flac",
    "alac",
    "ac3",
    "eac3",
    "pcm_u8",
    "pcm_s16le",
    "pcm_s24le",
    "pcm_s32le",
    "pcm_f32le",
    "pcm_alaw",
    "pcm_mulaw",
)
#: A conversion may take this long plus :data:`TIMEOUT_PER_SECOND` per second of recording, up to the ceiling.
TIMEOUT_BASE_SECONDS = 60
TIMEOUT_PER_SECOND = 0.5
#: Of ffmpeg's messages no more than this is read back (it logs errors only).
CAPTURE_BYTES = 64 * 1024
#: The file size limit sits this far above the output bound, so ``-fs`` stops ffmpeg cleanly first.
FSIZE_MARGIN_BYTES = 1024 * 1024
#: A task's output directory: the task id, a UUID.
_TASK_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PART_NAME = OUTPUT_NAME + ".part"


def conversion_timeout(duration_ms: int | None, ceiling: int) -> int:
    """The wall-clock limit of converting a recording of *duration_ms*: scaled to it, never past *ceiling*."""
    if duration_ms is None:
        return ceiling
    return min(ceiling, int(TIMEOUT_BASE_SECONDS + duration_ms / 1000 * TIMEOUT_PER_SECOND))


def task_output_dir(base: Path, task_id: str) -> Path | None:
    """The output directory of task *task_id* under *base*; None for anything but a UUID."""
    return base / task_id if _TASK_ID.fullmatch(task_id) else None


def ffmpeg_command(binary: str, source: Path, target: Path, max_bytes: int) -> list[str]:
    """The ffmpeg argument list (see the module docstring); both paths absolute, the output after ``--``."""
    return [
        binary,
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-threads",
        "1",
        # Input: a local file, a known container, audio decoders only, bounded probing.
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        ",".join(DEMUXERS),
        "-codec_whitelist",
        ",".join(DECODERS),
        "-probesize",
        str(PROBE_SIZE_BYTES),
        "-analyzeduration",
        str(ANALYZE_DURATION_US),
        "-i",
        str(source),
        # Output: the first audio stream only, no metadata, no chapters, no version strings.
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-fflags",
        "+bitexact",
        "-flags:a",
        "+bitexact",
        "-c:a",
        "libopus",
        "-b:a",
        str(OPUS_BITRATE),
        "-ac",
        str(OPUS_CHANNELS),
        "-ar",
        str(OPUS_SAMPLE_RATE),
        "-fs",
        str(max_bytes),
        "-f",
        "ogg",
        "--",
        str(target),
    ]


def _failed(code: str) -> ConversionResult:
    return ConversionResult(status="failed", error=code[:MAX_ERROR])


def _from_probe(source: Path) -> ConversionResult | int | None:
    """Probe *source*: a result when it cannot be converted, else its duration (None when unknown)."""
    probed = probe_file(source)
    if probed.status == "unavailable":
        return ConversionResult(status="unavailable", error=probed.error or "ffprobe_not_found")
    if probed.status != "ok" or probed.probe is None:
        return _failed(f"probe_{probed.error or 'failed'}")
    if not any(stream.type == "audio" for stream in probed.probe.streams):
        return _failed("no_audio_track")
    return probed.duration_ms


def convert_file(source: Path, out_dir: Path) -> ConversionResult:
    """Convert *source* into ``<out_dir>/audio.ogg``; *out_dir* must not exist yet. Never raises.

    On anything but success *out_dir* is removed again, so a failed or killed
    run leaves no partial file behind.
    """
    tool = ffmpeg_info()
    if tool.path is None:
        return ConversionResult(status="unavailable", error="ffmpeg_not_found")
    source = source.absolute()
    probed = _from_probe(source)
    if isinstance(probed, ConversionResult):
        return probed
    duration_ms = probed
    settings = get_media_tool_settings()
    max_bytes = output_limit(duration_ms)
    limits = ToolLimits(
        timeout_seconds=conversion_timeout(duration_ms, settings.ffmpeg_timeout_seconds),
        memory_bytes=settings.media_tool_memory_mb * 1024 * 1024,
        max_output_bytes=max_bytes + FSIZE_MARGIN_BYTES,
        max_capture_bytes=CAPTURE_BYTES,
    )
    if not out_dir.parent.is_dir():
        return _failed("output_dir_missing")
    try:
        out_dir.mkdir(mode=0o700)
    except FileExistsError:
        return _failed("output_exists")
    except OSError:
        return _failed("output_dir_missing")
    try:
        result = _run(tool.path, source, out_dir.absolute(), limits, max_bytes, duration_ms)
    except Exception as exc:  # the directory must still go  # noqa: BLE001
        logger.warning("Converting a recording failed: %s", type(exc).__name__)
        result = _failed(f"convert_error: {type(exc).__name__}")
    if result.status != "ok":
        shutil.rmtree(out_dir, ignore_errors=True)
    return result


def _run(
    binary: str, source: Path, out_dir: Path, limits: ToolLimits, max_bytes: int, duration_ms: int | None
) -> ConversionResult:
    part = out_dir / _PART_NAME
    try:
        run = run_media_tool(ffmpeg_command(binary, source, part, max_bytes), limits)
    except OSError as exc:
        return _failed(f"ffmpeg_not_runnable: {type(exc).__name__}")
    if run.timed_out:
        return _failed("timeout")
    size = part.stat().st_size if part.is_file() else 0
    if run.returncode == -signal.SIGXFSZ or size >= max_bytes:
        return _failed("output_too_large")
    if run.returncode != 0:
        # Only a fixed code leaves the worker: ffmpeg's own words may echo the file or hold addresses.
        logger.info("ffmpeg could not convert a recording: %s", _first_line(run.stderr, source))
        return _failed("ffmpeg_failed")
    if size == 0:
        return _failed("empty_output")
    os.replace(part, out_dir / OUTPUT_NAME)
    return ConversionResult(status="ok", output=OUTPUT_NAME, output_bytes=size, duration_ms=duration_ms)


def _first_line(stderr: bytes, path: Path) -> str | None:
    for line in stderr.decode("utf-8", "replace").splitlines():
        line = line.replace(str(path), "input").strip()
        if line:
            return line[:MAX_ERROR]
    return None
