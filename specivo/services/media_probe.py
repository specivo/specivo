"""Read a media file's technical metadata with ffprobe, and judge whether browsers play it.

Pure: no database, no settings beyond :mod:`specivo.core.media_tools`. Runs
in the media worker (``specivo.tasks.media``), which has neither.

- :func:`ffprobe_command` builds the argument list: headers only (``-show_format
  -show_streams``), the ``fd`` protocol only (the worker opens the file and
  hands ffprobe the descriptor: its sandbox lets it open no recording by path),
  the demuxers of the media types an upload may have only (no playlists,
  ``concat`` lists or image sequences that would open other files), and
  ``fd:`` after ``--``. A descriptor of a regular file seeks, so an MP4 whose
  index (``moov``) is at its end reads as well as any other.
- :func:`probe_file` runs it with :func:`~specivo.core.media_tools.run_media_tool`
  and returns a :class:`ProbeResult`: ``ok`` with the normalised data,
  ``failed`` with a short reason, or ``unavailable`` without ffprobe.
- :func:`normalise` keeps a small, bounded subset of ffprobe's JSON (never the
  raw dump): the container, each stream's type, codec, profile, size or sample
  rate and channels, bit rate, the creation time and the ffprobe version.
- :data:`PLAYABLE` is the fixed list of container and codec pairs current
  browsers play; :func:`playability` judges a probe against it.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import signal
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from specivo.core.media_tools import (
    NotIsolatedError,
    SandboxUnavailableError,
    ToolLimits,
    ToolRun,
    ffprobe_info,
    get_media_tool_settings,
    require_not_dumpable,
    run_media_tool,
    sandbox_plan,
)
from specivo.schemas.media_probe import (
    KNOWN_CODECS,
    KNOWN_PROFILES,
    MAX_DURATION_MS,
    MAX_STREAMS,
    MAX_TEXT,
    VERSION_PATTERN,
    MediaProbeOut,
    MediaStreamOut,
    Playable,
    ProbeError,
    ProbeResult,
)

logger = logging.getLogger(__name__)

#: How much ffprobe reads, and how long a stretch of media it decodes, to find the streams.
PROBE_SIZE_BYTES = 5_000_000
ANALYZE_DURATION_US = 5_000_000
#: ffprobe's JSON for one file is a few KiB; anything past this is refused as ``output_too_large``.
MAX_OUTPUT_BYTES = 1024 * 1024

#: Demuxers ffprobe may use: those of the types an upload can have (``meeting_media_types``).
#: ``mov`` reads MP4/M4A, ``matroska`` reads WebM; FLAC is in the playability list, not accepted yet.
DEMUXERS = ("mov", "mp3", "ogg", "wav", "matroska", "flac")

#: ffprobe's ``format_name`` -> the container name used here.
CONTAINERS: dict[str, str] = {
    "mov,mp4,m4a,3gp,3g2,mj2": "mp4",
    "mp3": "mp3",
    "ogg": "ogg",
    "wav": "wav",
    "matroska,webm": "webm",
    "flac": "flac",
}

_PCM = frozenset({"pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"})

#: What current browsers play: container -> stream type -> codecs. A file is playable when it has
#: an audio or video stream and every audio and video stream (cover pictures aside) is listed here.
PLAYABLE: dict[str, dict[str, frozenset[str]]] = {
    "mp3": {"audio": frozenset({"mp3"})},
    "mp4": {"audio": frozenset({"aac"}), "video": frozenset({"h264", "av1"})},
    "ogg": {"audio": frozenset({"opus", "vorbis"})},
    "webm": {"audio": frozenset({"opus", "vorbis"}), "video": frozenset({"vp8", "vp9", "av1"})},
    "flac": {"audio": frozenset({"flac"})},
    "wav": {"audio": _PCM},
}

#: Names for the reason a file is not playable.
CODEC_LABELS: dict[str, str] = {
    "hevc": "HEVC",
    "h264": "H.264",
    "av1": "AV1",
    "vp8": "VP8",
    "vp9": "VP9",
    "mpeg4": "MPEG-4 Part 2",
    "aac": "AAC",
    "mp3": "MP3",
    "opus": "Opus",
    "vorbis": "Vorbis",
    "flac": "FLAC",
    "alac": "ALAC",
    "ac3": "AC-3",
    "eac3": "E-AC-3",
}
CONTAINER_LABELS: dict[str, str] = {
    "mp4": "MP4",
    "mp3": "MP3",
    "ogg": "Ogg",
    "wav": "WAV",
    "webm": "WebM",
    "flac": "FLAC",
}


def ffprobe_command(binary: str, input_fd: int) -> list[str]:
    """The ffprobe argument list for the open file *input_fd*: headers only, that descriptor, known demuxers only."""
    return [
        binary,
        "-hide_banner",
        "-v",
        "error",
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        ",".join(DEMUXERS),
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        # Bound how much is read and decoded to find the streams (the defaults, made explicit).
        "-probesize",
        str(PROBE_SIZE_BYTES),
        "-analyzeduration",
        str(ANALYZE_DURATION_US),
        # The input: the descriptor the worker opened (the ``fd`` protocol's own option), nothing by name.
        "-fd",
        str(input_fd),
        "--",
        "fd:",
    ]


def probe_file(path: Path) -> ProbeResult:
    """Probe *path* with ffprobe and the configured limits; never raises.

    ``failed: unreadable`` only when ffprobe ran to its end and said it could
    not read the file (a non-zero exit); killed by a limit or a signal is
    ``ffprobe_killed``, which may pass and never discards the upload.
    """
    ready = _ready_tool()
    if isinstance(ready, ProbeResult):
        return ready
    binary, version = ready
    input_fd = _open_input(path)
    if input_fd is None:  # a mount or permission problem, never the file's fault
        return _failed("file_not_readable")
    try:
        run = _run_ffprobe(binary, input_fd)
    finally:
        os.close(input_fd)
    if isinstance(run, ProbeResult):
        return run
    failure = _failure(run, path)
    if failure is not None:
        return _failed(failure)
    try:
        raw = json.loads(run.stdout)
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return _failed("invalid_output")
    return result_from(raw, version)


def _ready_tool() -> tuple[str, str] | ProbeResult:
    """ffprobe's path and version when a probe may run here; else the result that says why not."""
    try:
        require_not_dumpable()
        sandbox_plan()
    except NotIsolatedError:
        logger.error("Media probe refused: the media worker could not be made not dumpable")
        return ProbeResult(status="unavailable", error="not_isolated")
    except SandboxUnavailableError as exc:
        logger.error("Media probe refused: ffprobe cannot be sandboxed here (%s)", exc)
        return ProbeResult(status="unavailable", error="sandbox_unavailable")
    tool = ffprobe_info()
    if tool.path is None:
        return ProbeResult(status="unavailable", error="ffprobe_not_found")
    if tool.version is None:  # it did not even answer -version: a broken binary, not a broken file
        return _failed("ffprobe_not_runnable")
    return tool.path, tool.version


#: Signals of a crash, as opposed to a limit (SIGKILL on the timeout, SIGXCPU, SIGXFSZ).
_CRASH_SIGNALS = frozenset({signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGABRT, signal.SIGFPE})
#: What ffprobe prints (AVERROR_INVALIDDATA) when the input is not a media file it can read.
_INVALID_DATA = "Invalid data found when processing input"


def _failure(run: ToolRun, path: Path) -> ProbeError | None:
    """Why the run gave no usable output, or None when it did.

    ``unreadable`` only on positive evidence: ffprobe exited with an error and
    said the input is invalid data. Any other error exit (a missing library, an
    option this build lacks, no memory) is ``ffprobe_failed``, which may pass.
    A crash is ``ffprobe_crashed``: final, never retried (a file that crashes
    the parser may be built to), and the file is kept.
    """
    if run.timed_out:
        return "timeout"
    if run.output_limited or len(run.stdout) > MAX_OUTPUT_BYTES:
        return "output_too_large"
    if run.returncode < 0:
        return "ffprobe_crashed" if -run.returncode in _CRASH_SIGNALS else "ffprobe_killed"
    if run.returncode == 0:
        return None
    # Only a fixed code leaves the worker: ffprobe's own words may echo the file or hold addresses.
    logger.info("ffprobe could not read a recording: %s", _first_line(run.stderr, path))
    return "unreadable" if _INVALID_DATA in run.stderr.decode("utf-8", "replace") else "ffprobe_failed"


def _open_input(path: Path) -> int | None:
    """*path* opened read-only for ffprobe to inherit; None when it is not a regular file this worker can read."""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.set_blocking(fd, True)
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def _run_ffprobe(binary: str, input_fd: int) -> ToolRun | ProbeResult:
    """Run ffprobe on the open file *input_fd* with the configured limits; a result when it could not run at all."""
    settings = get_media_tool_settings()
    limits = ToolLimits(
        timeout_seconds=settings.ffprobe_timeout_seconds,
        memory_bytes=settings.media_tool_memory_mb * 1024 * 1024,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    try:
        return run_media_tool(ffprobe_command(binary, input_fd), limits, pass_fds=(input_fd,))
    except NotIsolatedError:
        logger.error("Media probe refused: the media worker could not be made not dumpable")
        return ProbeResult(status="unavailable", error="not_isolated")
    except SandboxUnavailableError:
        return ProbeResult(status="unavailable", error="sandbox_unavailable")
    except OSError as exc:
        logger.warning("ffprobe could not be started: %s", type(exc).__name__)
        return _failed("ffprobe_not_runnable")


def result_from(raw: dict[str, Any], version: str | None) -> ProbeResult:
    """The result of ffprobe's JSON *raw*: ``ok`` when it holds an audio stream, else ``failed``.

    ``no_media_streams`` when it has neither audio nor video, ``no_audio_stream``
    for a video without sound: a meeting recording is there for what was said.
    Both delete the upload (``meeting_media_probe.REJECTED``). Judged over
    every stream ffprobe listed (its output is capped at 1 MiB), not only the
    first :data:`MAX_STREAMS` kept.
    """
    probe, duration_ms = normalise(raw, version)
    streams = raw.get("streams")
    kinds = {s.get("codec_type") for s in streams if isinstance(s, dict)} if isinstance(streams, list) else set()
    if not kinds & {"audio", "video"}:
        return _failed("no_media_streams")
    if "audio" not in kinds:
        return _failed("no_audio_stream")
    verdict, _reason = playability(probe)
    return ProbeResult(status="ok", duration_ms=duration_ms, probe=probe, playable=verdict)


def _failed(code: ProbeError) -> ProbeResult:
    return ProbeResult(status="failed", error=code)


def _first_line(stderr: bytes, path: Path) -> str | None:
    """ffprobe's first error line, without the file's path (it names the disk file)."""
    for line in stderr.decode("utf-8", "replace").splitlines():
        line = line.replace(str(path), "input").strip()
        if line:
            return line[:200]
    return None


# ---------------------------------------------------------------------------
# Normalising
# ---------------------------------------------------------------------------


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip()[:MAX_TEXT] or None


def _int(value: object, upper: int = 2**31 - 1) -> int | None:
    """A non-negative int from ffprobe's JSON (numbers or numeric strings); None for anything else."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value) if isinstance(value, int) else int(str(value))
    except TypeError, ValueError:
        return None
    return number if 0 <= number <= upper else None


def _duration_ms(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    ms = round(seconds * 1000)
    return ms if ms <= MAX_DURATION_MS else None


def _creation_time(value: object) -> str | None:
    """An ISO 8601 creation time between 1990 and 2100, in UTC; None for anything else."""
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if not 1990 <= parsed.year <= 2100:
        return None
    return parsed.astimezone(UTC).isoformat()


_STREAM_TYPES = frozenset({"audio", "video", "subtitle", "data", "attachment"})


def _stream(raw: dict[str, Any]) -> MediaStreamOut:
    kind = _text(raw.get("codec_type"))
    kind = kind if kind in _STREAM_TYPES else "unknown"
    codec = _text(raw.get("codec_name"))
    profile = _text(raw.get("profile"))
    stream = MediaStreamOut(
        type=kind,
        codec=None if codec is None else (codec if codec in KNOWN_CODECS else "other"),
        profile=profile if profile in KNOWN_PROFILES else None,
        bit_rate=_int(raw.get("bit_rate")),
    )
    if kind == "video":
        disposition = raw.get("disposition")
        stream.width = _int(raw.get("width"), 65535)
        stream.height = _int(raw.get("height"), 65535)
        stream.attached_pic = isinstance(disposition, dict) and disposition.get("attached_pic") == 1
    elif kind == "audio":
        stream.sample_rate = _int(raw.get("sample_rate"), 10_000_000)
        stream.channels = _int(raw.get("channels"), 1024)
    return stream


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[dict[str, Any]]:
    return [item for item in value[:MAX_STREAMS] if isinstance(item, dict)] if isinstance(value, list) else []


def _format(format_name: str | None) -> dict[str, Any]:
    """The container and format name kept for ffprobe's *format_name*: listed ones as they are, else ``other``."""
    known = CONTAINERS.get(format_name or "")
    return {"container": known or ("other" if format_name else None), "format_name": format_name if known else None}


def _version(version: str | None) -> str | None:
    return version if version and re.fullmatch(VERSION_PATTERN, version) else None


def _duration_of(fmt: dict[str, Any], streams_raw: list[dict[str, Any]]) -> int | None:
    """The container's duration, else the longest stream's."""
    duration = _duration_ms(fmt.get("duration"))
    if duration is not None:
        return duration
    durations = (_duration_ms(s.get("duration")) for s in streams_raw)
    return max((d for d in durations if d is not None), default=None)


def normalise(raw: dict[str, Any], version: str | None) -> tuple[MediaProbeOut, int | None]:
    """The kept subset of ffprobe's JSON (see the module docstring), every value bounded; and the duration."""
    fmt = _dict(raw.get("format"))
    streams_raw = _list(raw.get("streams"))
    probe = MediaProbeOut(
        **_format(_text(fmt.get("format_name"))),
        bit_rate=_int(fmt.get("bit_rate")),
        streams=[_stream(s) for s in streams_raw],
        creation_time=_creation_time(_dict(fmt.get("tags")).get("creation_time")),
        ffprobe_version=_version(version),
    )
    return probe, _duration_of(fmt, streams_raw)


# ---------------------------------------------------------------------------
# Playability
# ---------------------------------------------------------------------------


def _media_streams(probe: MediaProbeOut) -> list[MediaStreamOut]:
    """The audio and video streams that play: cover pictures (``attached_pic``) and data streams aside."""
    return [s for s in probe.streams if s.type in ("audio", "video") and not s.attached_pic]


def playability(probe: MediaProbeOut | None) -> tuple[Playable, dict[str, str] | None]:
    """Whether browsers play *probe*, and what is not playable (``codec``, ``type``, ``container``) when not."""
    if probe is None:
        return "unknown", None
    container = probe.container or "unknown"
    allowed = PLAYABLE.get(container)
    streams = _media_streams(probe)
    if not streams:
        return "unknown", None
    for stream in streams:
        codec = stream.codec or "unknown"
        if allowed is None or codec not in allowed.get(stream.type, frozenset()):
            return "no", {"codec": codec, "type": stream.type, "container": container}
    return "yes", None


def unplayable_reason(probe: MediaProbeOut | None) -> dict[str, str] | None:
    """Labels for the reason *probe* is not playable (``codec``, ``type``, ``container``), or None."""
    verdict, reason = playability(probe)
    if verdict != "no" or reason is None:
        return None
    return {
        "codec": CODEC_LABELS.get(reason["codec"], reason["codec"].upper()),
        "type": reason["type"],
        "container": CONTAINER_LABELS.get(reason["container"], reason["container"]),
    }
