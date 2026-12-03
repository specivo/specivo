"""Real media files for the metadata tests, made with the ffmpeg command line (no binary files in the repository).

Each is 1-3 s long (the 60 s one is mono speech-rate audio, a few KiB).
Tests that need them carry :data:`needs_ffmpeg`, so they skip cleanly on a
host without ffmpeg; CI and the Docker image have it. :func:`make` caches a
sample per test session, so every module asks for what it needs.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

needs_ffmpeg = pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None, reason="ffmpeg and ffprobe are not installed on this host"
)

_TONE = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration={seconds}"]
_PICTURE = ["-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration={seconds}"]

#: name -> (seconds, inputs, encoder options, file name)
RECIPES: dict[str, tuple[float, list[str], list[str], str]] = {
    "mp3": (2, _TONE, ["-c:a", "libmp3lame", "-b:a", "64k"], "tone.mp3"),
    "m4a": (2, _TONE, ["-c:a", "aac", "-b:a", "64k"], "tone.m4a"),
    "opus": (2, _TONE, ["-c:a", "libopus", "-b:a", "32k"], "tone.ogg"),
    "wav": (1, _TONE, ["-c:a", "pcm_s16le", "-ar", "8000", "-ac", "1"], "tone.wav"),
    "h264": (1, _PICTURE + _TONE, ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"], "clip.mp4"),
    "hevc": (1, _PICTURE + _TONE, ["-c:v", "libx265", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"], "hevc.mp4"),
    "vp9": (1, _PICTURE + _TONE, ["-c:v", "libvpx-vp9", "-c:a", "libopus", "-shortest"], "clip.webm"),
    "silent": (1, _PICTURE, ["-c:v", "libx264", "-pix_fmt", "yuv420p"], "silent.mp4"),
    "minute": (60, _TONE, ["-c:a", "libmp3lame", "-b:a", "8k", "-ac", "1", "-ar", "8000"], "minute.mp3"),
    "tagged": (
        1,
        _TONE,
        ["-c:a", "aac", "-metadata", "creation_time=2026-11-20T09:30:00Z", "-metadata", "title=Weekly sync"],
        "tagged.m4a",
    ),
}

_cache: dict[tuple[Path, str], Path] = {}


def encoder_available(encoder: str) -> bool:
    """Whether this ffmpeg has *encoder* (libx265 is missing from some builds)."""
    if FFMPEG is None:
        return False
    listed = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True, check=False)
    return any(line.split()[1:2] == [encoder] for line in listed.stdout.splitlines() if line.strip())


def make(directory: Path, name: str) -> Path:
    """The sample *name* (see :data:`RECIPES`) in *directory*, made once."""
    key = (directory, name)
    if key in _cache and _cache[key].exists():
        return _cache[key]
    assert FFMPEG is not None
    seconds, inputs, options, filename = RECIPES[name]
    target = directory / filename
    command = [
        FFMPEG,
        "-hide_banner",
        "-v",
        "error",
        "-y",
        *(part.format(seconds=seconds) for part in inputs),
        *options,
        str(target),
    ]
    subprocess.run(command, check=True, capture_output=True, timeout=120)
    _cache[key] = target
    return target


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory of this session for generated samples."""
    return tmp_path_factory.mktemp("media-samples")
