"""Converting a recording to audio-only Opus: the ffmpeg arguments, the limits, the result schema, the output check.

Real ffmpeg and ffprobe on generated 1-3 s samples (``tests.fixtures.media_samples``)
where a file is converted; the Ogg checks also run on bytes built here, so
each refusal is reached on purpose. A fake ffmpeg (a shell script) stands in
only for the timeout.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import struct
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from specivo.core import media_tools
from specivo.schemas.media_convert import MAX_OUTPUT_BYTES, OUTPUT_NAME, ConversionResult, output_limit
from specivo.services.media_convert import (
    TIMEOUT_BASE_SECONDS,
    conversion_timeout,
    convert_file,
    ffmpeg_command,
    task_output_dir,
)
from specivo.services.meeting_media_output import (
    InvalidOutput,
    check_ogg_opus,
    import_output,
    remove_output_dir,
    sweep_output_dirs,
)
from tests.fixtures.media_samples import FFMPEG, FFPROBE, make, media_dir, needs_ffmpeg  # noqa: F401

pytestmark = pytest.mark.unit


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The media tool settings read afresh: the real ffmpeg and ffprobe, a short ceiling."""
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setenv("FFMPEG_TIMEOUT_SECONDS", "120")
    media_tools.reset_media_tools()
    yield tmp_path
    media_tools.reset_media_tools()


def _probe(path: Path) -> dict:
    assert FFPROBE is not None
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return json.loads(out.stdout)


def _out_dir(base: Path) -> tuple[str, Path]:
    task_id = str(uuid.uuid4())
    base.mkdir(parents=True, exist_ok=True)
    out = task_output_dir(base, task_id)
    assert out is not None
    return task_id, out


# ---------------------------------------------------------------------------
# The command and the limits
# ---------------------------------------------------------------------------


def test_the_command_reads_one_local_file_and_writes_audio_only_without_metadata() -> None:
    argv = ffmpeg_command("/usr/bin/ffmpeg", Path("/in/a.mp4"), 5000)
    assert argv[0] == "/usr/bin/ffmpeg"
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-format_whitelist") + 1] == "mov,mp3,ogg,wav,matroska,flac"
    decoders = argv[argv.index("-codec_whitelist") + 1].split(",")
    assert "h264" not in decoders and "hevc" not in decoders and "aac" in decoders
    assert argv[argv.index("-i") + 1] == "/in/a.mp4"
    assert argv[argv.index("-map") + 1] == "0:a:0"
    assert {"-vn", "-sn", "-dn", "-nostdin"} <= set(argv)
    assert argv[argv.index("-map_metadata") + 1] == "-1"
    assert argv[argv.index("-map_chapters") + 1] == "-1"
    assert argv[argv.index("-c:a") + 1] == "libopus"
    assert argv[argv.index("-fs") + 1] == "5000"
    # No output path at all: its standard output, a file the task opened, after --.
    assert argv[-2:] == ["--", "pipe:1"]
    assert argv[argv.index("-loglevel") + 1] == "fatal"


def test_the_timeout_scales_with_the_duration_up_to_the_ceiling() -> None:
    assert conversion_timeout(0, 3600) == TIMEOUT_BASE_SECONDS
    assert conversion_timeout(600_000, 3600) == TIMEOUT_BASE_SECONDS + 60
    assert conversion_timeout(24 * 3600 * 1000, 3600) == 3600
    assert conversion_timeout(None, 900) == 900
    assert conversion_timeout(1000, 5) == 5


def test_the_output_bound_follows_the_duration_with_a_cap() -> None:
    assert output_limit(60_000) < output_limit(3_600_000) < MAX_OUTPUT_BYTES
    # An hour of 32 kb/s audio is about 14 MB; the bound leaves room for VBR but not much more.
    assert 14_000_000 < output_limit(3_600_000) < 30_000_000
    assert output_limit(None) == MAX_OUTPUT_BYTES
    assert output_limit(7 * 24 * 3600 * 1000) == MAX_OUTPUT_BYTES


@pytest.mark.parametrize("task_id", ["../x", "a/b", "", "not-a-uuid", "00000000-0000-0000-0000-00000000000g"])
def test_a_task_directory_is_a_uuid_or_nothing(tmp_path: Path, task_id: str) -> None:
    assert task_output_dir(tmp_path, task_id) is None


@pytest.mark.parametrize(
    "raw",
    [
        {"status": "ok"},  # no output named
        {"status": "ok", "output": "../../attachments/x.mp3", "output_bytes": 10},
        {"status": "ok", "output": OUTPUT_NAME, "output_bytes": MAX_OUTPUT_BYTES + 1},
        {"status": "ok", "output": OUTPUT_NAME, "output_bytes": 10, "error": "x"},
        {"status": "failed"},  # no reason
        {"status": "failed", "error": "x", "output": OUTPUT_NAME, "output_bytes": 10},
        {"status": "failed", "error": "x" * 201},
        {"status": "ok", "output": OUTPUT_NAME, "output_bytes": 10, "extra": 1},
        {"status": "done", "error": "x"},
    ],
)
def test_the_result_schema_is_strict(raw: dict) -> None:
    with pytest.raises(ValidationError):
        ConversionResult.model_validate(raw)


# ---------------------------------------------------------------------------
# Real conversions
# ---------------------------------------------------------------------------


@needs_ffmpeg
def test_mp3_becomes_opus(tools: Path, media_dir: Path) -> None:  # noqa: F811
    task_id, out = _out_dir(tools / "out")
    result = convert_file(make(media_dir, "mp3"), out)
    assert result.status == "ok", result
    produced = out / OUTPUT_NAME
    assert result.output_bytes == produced.stat().st_size
    probed = _probe(produced)
    assert [s["codec_type"] for s in probed["streams"]] == ["audio"]
    assert probed["streams"][0]["codec_name"] == "opus"
    assert probed["format"]["format_name"] == "ogg"
    assert abs(float(probed["format"]["duration"]) * 1000 - 2000) < 100
    assert not (out / (OUTPUT_NAME + ".part")).exists()


@needs_ffmpeg
def test_h264_aac_mp4_becomes_opus_without_a_video_stream(tools: Path, media_dir: Path) -> None:  # noqa: F811
    _task, out = _out_dir(tools / "out")
    result = convert_file(make(media_dir, "h264"), out)
    assert result.status == "ok", result
    probed = _probe(out / OUTPUT_NAME)
    assert [s["codec_type"] for s in probed["streams"]] == ["audio"]
    assert probed["streams"][0]["codec_name"] == "opus"
    info = check_ogg_opus(out / OUTPUT_NAME)
    assert info.channels == 1 and abs(info.duration_ms - 1000) < 100


@needs_ffmpeg
def test_a_video_without_audio_fails_as_no_audio_track(tools: Path, media_dir: Path) -> None:  # noqa: F811
    assert FFMPEG is not None
    silent = tools / "silent.mp4"
    subprocess.run(
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=1", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", str(silent)],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    _task, out = _out_dir(tools / "out")
    result = convert_file(silent, out)
    assert result.status == "failed" and result.error == "no_audio_track"
    assert not out.exists()


@needs_ffmpeg
def test_a_corrupt_file_fails_and_leaves_nothing(tools: Path, media_dir: Path) -> None:  # noqa: F811
    broken = tools / "broken.mp4"
    broken.write_bytes(make(media_dir, "h264").read_bytes()[:400])
    _task, out = _out_dir(tools / "out")
    result = convert_file(broken, out)
    assert result.status == "failed"
    assert result.error is not None and result.error.startswith(("probe_", "ffmpeg_failed", "no_audio_track"))
    assert not out.exists()


@needs_ffmpeg
def test_a_conversion_past_its_timeout_is_killed_and_leaves_nothing(
    tools: Path,
    media_dir: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = tools / "ffmpeg"
    part_marker = tools / "partial"
    slow.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-version" ]; then echo "ffmpeg version 9.9-test"; exit 0; fi\n'
        "for last; do :; done\n"  # the output path is the last argument
        f'printf partial > "$last"; touch {part_marker}; sleep 30\n',
        encoding="utf-8",
    )
    slow.chmod(slow.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FFMPEG_PATH", str(slow))
    monkeypatch.setenv("FFMPEG_TIMEOUT_SECONDS", "1")
    media_tools.reset_media_tools()
    _task, out = _out_dir(tools / "out")
    started = time.monotonic()
    result = convert_file(make(media_dir, "mp3"), out)
    assert time.monotonic() - started < 15
    assert result.status == "failed" and result.error == "timeout"
    assert part_marker.exists()  # it had started writing
    assert not out.exists()  # and nothing of it is left


@needs_ffmpeg
def test_metadata_is_stripped(tools: Path, media_dir: Path) -> None:  # noqa: F811
    assert FFMPEG is not None
    tagged = tools / "tagged.m4a"
    subprocess.run(
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
         "-c:a", "aac", "-metadata", "title=Quarterly review", "-metadata", "artist=Alex Kim",
         "-metadata", "location=+13.7563+100.5018/",
         "-metadata", "com.apple.quicktime.location.ISO6709=+13.7563+100.5018/",
         "-metadata", "creation_time=2026-11-20T09:30:00Z", "-metadata:s:a:0", "handler_name=Office Mic",
         str(tagged)],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    source_tags = json.dumps(_probe(tagged)).lower()
    assert "quarterly review" in source_tags and "alex kim" in source_tags and "+13.7563" in source_tags

    _task, out = _out_dir(tools / "out")
    result = convert_file(tagged, out)
    assert result.status == "ok", result
    produced = out / OUTPUT_NAME
    probed = _probe(produced)
    text = json.dumps(probed).lower()
    for gone in ("quarterly review", "alex kim", "13.7563", "2026-11-20", "office mic", "creation_time", "title"):
        assert gone not in text, gone
    assert not probed["format"].get("tags")
    # The bytes too, not only what ffprobe shows; the main side's check agrees.
    raw = produced.read_bytes()
    assert b"Alex Kim" not in raw and b"13.7563" not in raw and b"Quarterly" not in raw
    check_ogg_opus(produced)


# ---------------------------------------------------------------------------
# The main side's check of the output
# ---------------------------------------------------------------------------


def _page(serial: int, sequence: int, flags: int, granule: int, body: bytes) -> bytes:
    segments: list[int] = []
    rest = len(body)
    while rest >= 255:
        segments.append(255)
        rest -= 255
    segments.append(rest)
    header = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, serial, sequence, 0, len(segments))
    return header + bytes(segments) + body


def _head(channels: int = 1) -> bytes:
    return b"OpusHead" + struct.pack("<BBHIhB", 1, channels, 312, 48000, 0, 0)


def _tags(*comments: bytes) -> bytes:
    vendor = b"Lavf"
    body = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(comments))
    for comment in comments:
        body += struct.pack("<I", len(comment)) + comment
    return body


def _ogg(*, tags: bytes | None = None, extra: bytes = b"", granule: int = 48312, serial: int = 7) -> bytes:
    return (
        _page(serial, 0, 0x02, 0, _head())
        + _page(serial, 1, 0, 0, tags if tags is not None else _tags(b"encoder=Lavc libopus"))
        + _page(serial, 2, 0x04, granule, b"\x00" * 50)
        + extra
    )


def test_the_duration_may_be_a_little_short_never_long() -> None:
    from specivo.services.meeting_media_output import duration_matches

    assert duration_matches(60_000, 60_000)
    assert duration_matches(55_000, 60_000)  # a video's sound often starts late
    assert not duration_matches(30_000, 60_000)  # cut off, or a few good frames of a broken file
    assert not duration_matches(62_000, 60_000)
    assert duration_matches(1_900, 2_000) and not duration_matches(100, 2_000)


def test_a_plain_opus_file_passes_with_its_duration(tmp_path: Path) -> None:
    path = tmp_path / "a.ogg"
    path.write_bytes(_ogg())
    assert check_ogg_opus(path).duration_ms == 1000


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"ID3\x04" + b"\x00" * 100, "not_ogg"),
        (_ogg(tags=_tags(b"encoder=Lavc", b"title=Quarterly review")), "metadata_present"),
        (_ogg(tags=_tags(b"LOCATION=+13.7563+100.5018/")), "metadata_present"),
        (_ogg(extra=_page(7, 3, 0, 96000, b"\x00" * 10)), "data_after_end"),
        (_ogg(extra=_page(9, 0, 0x02, 0, b"\x01vorbis" + b"\x00" * 23)), "extra_stream"),
        (_ogg()[:-20], "ogg_truncated"),
        (_page(7, 0, 0x02, 0, _head()) + _page(7, 1, 0, 0, _tags()), "ogg_truncated"),
        (
            _page(7, 0, 0x02, 0, _head()) + _page(7, 2, 0, 0, _tags()) + _page(7, 3, 0x04, 9000, b"x"),
            "ogg_sequence_gap",
        ),
        (_page(7, 0, 0x02, 0, b"\x01vorbis" + b"\x00" * 23), "opus_head_missing"),
        (_page(7, 0, 0x02, 0, _head(channels=6)) + _page(7, 1, 0, 0, _tags()), "opus_head_invalid"),
        (_ogg(granule=100), "empty_output"),
    ],
    ids=[
        "mp3",
        "title",
        "location",
        "after-end",
        "second-stream",
        "cut",
        "headers-only",
        "gap",
        "vorbis",
        "6ch",
        "zero",
    ],
)
def test_anything_but_a_plain_opus_file_is_refused(tmp_path: Path, content: bytes, code: str) -> None:
    path = tmp_path / "a.ogg"
    path.write_bytes(content)
    with pytest.raises(InvalidOutput) as refused:
        check_ogg_opus(path)
    assert refused.value.code == code


def _left(base: Path, content: bytes) -> str:
    task_id, out = _out_dir(base)
    out.mkdir()
    (out / OUTPUT_NAME).write_bytes(content)
    return task_id


def test_the_output_is_copied_checked_and_never_followed_through_a_link(tmp_path: Path) -> None:
    base, uploads = tmp_path / "out", tmp_path / "attachments"
    task_id = _left(base, _ogg())
    imported = import_output(base, task_id, uploads, 1000)
    assert imported.path.parent == uploads and imported.path.name.startswith(".media-")
    assert imported.path.read_bytes() == _ogg() and imported.filesize == len(_ogg())

    # A link to a stored recording instead of a file: refused, and the target is untouched.
    secret = tmp_path / "stored.mp3"
    secret.write_bytes(b"ID3 not yours")
    linked, out = _out_dir(base)
    out.mkdir()
    os.symlink(secret, out / OUTPUT_NAME)
    with pytest.raises(InvalidOutput, match="output_missing"):
        import_output(base, linked, uploads, 1000)
    # The directory itself a link: refused too.
    dir_link, out = _out_dir(base)
    os.symlink(tmp_path, out)
    with pytest.raises(InvalidOutput, match="output_missing"):
        import_output(base, dir_link, uploads, 1000)
    remove_output_dir(base, linked)
    remove_output_dir(base, dir_link)
    assert secret.read_bytes() == b"ID3 not yours" and tmp_path.is_dir()
    assert sorted(p.name for p in uploads.iterdir()) == [imported.path.name]


def test_a_wrong_duration_or_an_oversized_output_is_refused_and_leaves_no_copy(tmp_path: Path) -> None:
    base, uploads = tmp_path / "out", tmp_path / "attachments"
    task_id = _left(base, _ogg())
    with pytest.raises(InvalidOutput, match="duration_mismatch"):
        import_output(base, task_id, uploads, 3000)
    big = _left(base, _ogg(extra=b"\x00" * (output_limit(1000) + 1)))
    with pytest.raises(InvalidOutput, match="output_too_large"):
        import_output(base, big, uploads, 1000)
    assert not uploads.exists() or list(uploads.iterdir()) == []


def test_stale_output_directories_are_swept(tmp_path: Path) -> None:
    base = tmp_path / "out"
    old = _left(base, b"x")
    fresh = _left(base, b"y")
    (base / "not-a-task").mkdir()
    past = time.time() - 7200
    os.utime(base / old, (past, past))
    assert sweep_output_dirs(base, time.time() - 3600) == 1
    assert sorted(p.name for p in base.iterdir()) == sorted([fresh, "not-a-task"])
    shutil.rmtree(base)
    assert sweep_output_dirs(base, time.time()) == 0
