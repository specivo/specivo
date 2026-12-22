"""Probing media with the real ffprobe: duration, codecs, playability, and every way a probe fails.

The happy paths run ffprobe on files the real ffmpeg made (``tests.fixtures.media_samples``),
and skip cleanly without ffmpeg. The failure paths use a truncated file, a
text file, a playlist, and fake ffprobe executables (a real script set through
``FFPROBE_PATH``), not mocks of ``subprocess``.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from specivo.core import media_tools
from specivo.core.config import Settings
from specivo.schemas.media_probe import MediaProbeOut, ProbeResult
from specivo.services import media_probe
from specivo.services.media_probe import PLAYABLE, ffprobe_command, normalise, playability, probe_file
from tests.fixtures import media_samples
from tests.fixtures.media_samples import encoder_available, make, media_dir, needs_ffmpeg  # noqa: F401

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def fresh_detection(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test detects ffprobe again, after any FFPROBE_PATH it sets."""
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_TIMEOUT_SECONDS", raising=False)
    media_tools.reset_media_tools()
    yield
    media_tools.reset_media_tools()


@pytest.fixture(autouse=True)
def probed_files(tmp_path: Path) -> None:
    """The files the fake ffprobe tests point at: they must exist and be readable to be probed at all."""
    for name in ("any.mp3", "any.mp4"):
        (tmp_path / name).write_bytes(b"x")


def fake_ffprobe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """A fake ffprobe script used through FFPROBE_PATH; it answers -version like the real one."""
    path = tmp_path / "fake-ffprobe"
    path.write_text(
        '#!/bin/sh\nif [ "$1" = "-version" ]; then echo "ffprobe version 0.0-fake"; exit 0; fi\n' + body + "\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FFPROBE_PATH", str(path))
    media_tools.reset_media_tools()
    return path


def _codecs(result: ProbeResult) -> list[tuple[str, str | None]]:
    assert result.probe is not None
    return [(s.type, s.codec) for s in result.probe.streams]


# ---------------------------------------------------------------------------
# Real files
# ---------------------------------------------------------------------------


@needs_ffmpeg
def test_mp3_duration_codec_and_playable(media_dir: Path) -> None:  # noqa: F811
    result = probe_file(make(media_dir, "mp3"))
    assert result.status == "ok", result.error
    assert result.duration_ms is not None and abs(result.duration_ms - 2000) <= 50
    assert _codecs(result) == [("audio", "mp3")]
    assert result.playable == "yes"
    assert result.probe is not None
    assert result.probe.container == "mp3"
    assert result.probe.streams[0].sample_rate == 48000
    assert result.probe.streams[0].channels == 1
    assert result.probe.ffprobe_version


@needs_ffmpeg
@pytest.mark.parametrize(
    ("sample", "container", "codecs"),
    [
        ("m4a", "mp4", [("audio", "aac")]),
        ("opus", "ogg", [("audio", "opus")]),
        ("wav", "wav", [("audio", "pcm_s16le")]),
        ("h264", "mp4", [("video", "h264"), ("audio", "aac")]),
        ("vp9", "webm", [("video", "vp9"), ("audio", "opus")]),
    ],
)
def test_browser_formats_are_playable(media_dir: Path, sample: str, container: str, codecs: list) -> None:  # noqa: F811
    result = probe_file(make(media_dir, sample))
    assert result.status == "ok", result.error
    assert result.probe is not None and result.probe.container == container
    assert _codecs(result) == codecs
    assert result.playable == "yes"


@needs_ffmpeg
def test_video_streams_carry_their_size(media_dir: Path) -> None:  # noqa: F811
    result = probe_file(make(media_dir, "h264"))
    assert result.probe is not None
    video = result.probe.streams[0]
    assert (video.width, video.height) == (64, 48)
    assert video.profile


@needs_ffmpeg
def test_hevc_in_mp4_is_not_playable_with_a_reason(media_dir: Path) -> None:  # noqa: F811
    if not encoder_available("libx265"):
        pytest.skip("this ffmpeg has no HEVC encoder (libx265)")
    result = probe_file(make(media_dir, "hevc"))
    assert result.status == "ok", result.error
    assert ("video", "hevc") in _codecs(result)
    assert result.playable == "no"
    assert media_probe.unplayable_reason(result.probe) == {"codec": "HEVC", "type": "video", "container": "MP4"}


@needs_ffmpeg
def test_a_file_named_for_another_format_is_probed_as_what_it_is(media_dir: Path, tmp_path: Path) -> None:  # noqa: F811
    disguised = tmp_path / "x.mp3"
    shutil.copy(make(media_dir, "opus"), disguised)
    result = probe_file(disguised)
    assert result.status == "ok"
    assert _codecs(result) == [("audio", "opus")]
    assert result.probe is not None and result.probe.container == "ogg"


@needs_ffmpeg
def test_creation_time_is_kept(media_dir: Path) -> None:  # noqa: F811
    result = probe_file(make(media_dir, "tagged"))
    assert result.probe is not None
    assert result.probe.creation_time == "2026-11-20T09:30:00+00:00"
    # Other tags (the title) are not kept.
    assert "Weekly sync" not in result.model_dump_json()


@needs_ffmpeg
def test_a_path_with_a_leading_dash_and_spaces_is_passed_safely(media_dir: Path, tmp_path: Path) -> None:  # noqa: F811
    odd = tmp_path / "-v quiet; echo pwned.mp3"
    shutil.copy(make(media_dir, "mp3"), odd)
    result = probe_file(odd)
    assert result.status == "ok", result.error
    assert _codecs(result) == [("audio", "mp3")]


@needs_ffmpeg
def test_a_relative_path_is_probed_from_the_working_directory(
    media_dir: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored files' directory is relative by default (``data/attachments``); the tool runs elsewhere."""
    (tmp_path / "data").mkdir()
    shutil.copy(make(media_dir, "mp3"), tmp_path / "data" / "rec.mp3")
    monkeypatch.chdir(tmp_path)
    result = probe_file(Path("data/rec.mp3"))
    assert result.status == "ok", result.error


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def test_the_command_is_an_argument_list_limited_to_one_open_file_and_known_demuxers() -> None:
    command = ffprobe_command("/usr/bin/ffprobe", 7)
    assert isinstance(command, list) and all(isinstance(part, str) for part in command)
    assert command[0] == "/usr/bin/ffprobe"
    # No protocol that opens anything by name: only the descriptor the worker opened.
    assert command[command.index("-protocol_whitelist") + 1] == "fd"
    assert set(command[command.index("-format_whitelist") + 1].split(",")) == set(media_probe.DEMUXERS)
    assert {"-show_format", "-show_streams"} <= set(command)
    assert "-show_frames" not in command and "-show_packets" not in command
    # The input is the last argument, right after the end of the options; no path at all.
    assert command[-4:] == ["-fd", "7", "--", "fd:"]


@needs_ffmpeg
def test_a_playlist_is_refused_and_opens_nothing_else(media_dir: Path, tmp_path: Path) -> None:  # noqa: F811
    target = make(media_dir, "mp3")
    for name, body in (
        ("list.m3u8", f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{target}\n#EXT-X-ENDLIST\n"),
        ("list.txt", f"ffconcat version 1.0\nfile '{target}'\n"),
    ):
        playlist = tmp_path / name
        playlist.write_text(body, encoding="utf-8")
        result = probe_file(playlist)
        assert result.status == "failed", name
        # ffprobe reads the open file by content, with no name to go by: the concat list is refused by
        # the demuxer whitelist, and an HLS playlist is not even taken for one (HLS needs its
        # extension), so it is invalid data. Either way nothing else is opened.
        assert result.error in ("ffprobe_failed", "unreadable"), result.error
        # The error names no path of the host.
        assert str(tmp_path) not in result.error


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


@needs_ffmpeg
def test_a_truncated_file_fails_with_a_reason(media_dir: Path, tmp_path: Path) -> None:  # noqa: F811
    whole = make(media_dir, "h264").read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole[: len(whole) // 2])
    result = probe_file(cut)
    assert result.status == "failed"
    assert result.error == "unreadable"
    assert result.playable == "unknown"


@needs_ffmpeg
def test_a_text_file_named_mp4_fails(tmp_path: Path) -> None:
    text = tmp_path / "notes.mp4"
    text.write_text("These are meeting notes, not a recording.\n" * 20, encoding="utf-8")
    result = probe_file(text)
    assert result.status == "failed"
    assert result.error == "unreadable"


def test_a_missing_ffprobe_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FFPROBE_PATH", str(tmp_path / "no" / "ffprobe"))
    media_tools.reset_media_tools()
    result = probe_file(tmp_path / "any.mp3")
    assert result.status == "unavailable"
    assert result.error == "ffprobe_not_found"


def test_a_probe_past_the_timeout_is_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(tmp_path, monkeypatch, "sleep 30")
    monkeypatch.setenv("FFPROBE_TIMEOUT_SECONDS", "1")
    media_tools.reset_media_tools()
    result = probe_file(tmp_path / "any.mp3")
    assert result.status == "failed" and result.error == "timeout"
    # The worker carries on: the next probe runs normally.
    fake_ffprobe(
        tmp_path,
        monkeypatch,
        'echo \'{"format": {"format_name": "mp3"}, "streams": [{"codec_type": "audio", "codec_name": "mp3"}]}\'',
    )
    assert probe_file(tmp_path / "any.mp3").status == "ok"


def test_invalid_json_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(tmp_path, monkeypatch, "echo '{not json'")
    result = probe_file(tmp_path / "any.mp3")
    assert result.status == "failed" and result.error == "invalid_output"


def test_json_that_is_not_an_object_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(tmp_path, monkeypatch, "echo '[1, 2]'")
    assert probe_file(tmp_path / "any.mp3").error == "invalid_output"


def test_flooding_output_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(tmp_path, monkeypatch, "yes '{}'")
    result = probe_file(tmp_path / "any.mp3")
    assert result.status == "failed" and result.error == "output_too_large"


def test_no_audio_or_video_stream_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(
        tmp_path, monkeypatch, 'echo \'{"format": {"format_name": "mp3"}, "streams": [{"codec_type": "data"}]}\''
    )
    assert probe_file(tmp_path / "any.mp3").error == "no_media_streams"


def test_a_failing_ffprobe_gives_a_fixed_code_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ffprobe's own words (which may echo the file, or hold addresses) stay in the worker's log."""
    target = tmp_path / "rec.mp3"
    target.write_bytes(b"x")
    fake_ffprobe(
        tmp_path,
        monkeypatch,
        f'echo "[mp3 @ 0x7f00aa] {target}: Invalid data found when processing input <script>" >&2; exit 1',
    )
    with caplog.at_level("INFO", logger="specivo.services.media_probe"):
        result = probe_file(target)
    assert result.status == "failed"
    assert result.error == "unreadable"
    assert str(target) not in caplog.text and "Invalid data" in caplog.text


@pytest.mark.parametrize(
    "stderr",
    ["Permission denied", "Cannot allocate memory", "Unrecognized option 'format_whitelist'", "Input/output error"],
)
def test_an_error_exit_without_an_invalid_data_verdict_is_not_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    target = tmp_path / "rec.mp3"
    target.write_bytes(b"x")
    fake_ffprobe(tmp_path, monkeypatch, f'echo "{target}: {stderr}" >&2; exit 1')
    assert probe_file(target).error == "ffprobe_failed"


def test_a_crash_is_final_but_not_a_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "rec.mp3"
    target.write_bytes(b"x")
    fake_ffprobe(tmp_path, monkeypatch, "kill -SEGV $$")
    assert probe_file(target).error == "ffprobe_crashed"


def test_a_file_the_worker_cannot_read_is_not_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "rec.mp3"
    target.write_bytes(b"x")
    target.chmod(0)
    fake_ffprobe(tmp_path, monkeypatch, 'echo "Invalid data found when processing input" >&2; exit 1')
    try:
        assert probe_file(target).error == "file_not_readable"
    finally:
        target.chmod(0o600)


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_only_a_regular_file_is_handed_to_ffprobe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """A symlink is not followed (O_NOFOLLOW) and a FIFO is neither waited on nor probed."""
    real = tmp_path / "real.mp3"
    real.write_bytes(b"x")
    target = tmp_path / "rec.mp3"
    if kind == "symlink":
        target.symlink_to(real)
    else:
        os.mkfifo(target)
    fake_ffprobe(tmp_path, monkeypatch, "echo '{}'")
    assert probe_file(target).error == "file_not_readable"


def test_a_binary_that_does_not_answer_version_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "rec.mp3"
    target.write_bytes(b"x")
    broken = tmp_path / "ffprobe"
    broken.write_text("#!/bin/sh\necho 'Invalid data found when processing input' >&2; exit 1\n", encoding="utf-8")
    broken.chmod(0o755)
    monkeypatch.setenv("FFPROBE_PATH", str(broken))
    media_tools.reset_media_tools()
    assert probe_file(target).error == "ffprobe_not_runnable"


def test_the_audio_check_sees_every_stream_not_only_the_kept_ones() -> None:
    from specivo.services.media_probe import result_from

    streams = [{"codec_type": "data", "codec_name": "bin_data"}] * 20 + [{"codec_type": "audio", "codec_name": "aac"}]
    result = result_from({"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}, "streams": streams}, "7.1")
    assert result.status == "ok"


# ---------------------------------------------------------------------------
# Normalising and playability (pure)
# ---------------------------------------------------------------------------


def test_normalise_bounds_what_a_crafted_file_declares() -> None:
    raw = {
        "format": {
            "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            "duration": "1e30",
            "bit_rate": "-5",
            "tags": {"creation_time": "1800-01-01T00:00:00Z", "location": "+13.7563+100.5018/"},
        },
        "streams": [{"codec_type": "audio", "codec_name": "a" * 500, "sample_rate": "48000", "duration": "3.5"}] * 100,
    }
    probe, duration = normalise(raw, "7.1")
    assert duration == 3500  # the container's absurd duration is not believed, the streams' is
    assert len(probe.streams) == media_probe.MAX_STREAMS
    assert probe.streams[0].codec == "other"  # not an allow-listed codec name
    assert probe.bit_rate is None
    assert probe.creation_time is None
    assert "location" not in probe.model_dump_json()
    assert probe.container == "mp4"


def test_normalise_takes_garbage_without_raising() -> None:
    for raw in ({}, {"format": "x", "streams": "y"}, {"format": {"duration": "nan"}, "streams": [1, None, "z"]}):
        probe, duration = normalise(raw, None)  # type: ignore[arg-type]
        assert duration is None and probe.streams == []


def _probe(container: str, *streams: tuple[str, str], attached: bool = False) -> MediaProbeOut:
    return MediaProbeOut.model_validate(
        {
            "container": container,
            "streams": [
                {"type": kind, "codec": codec, "attached_pic": attached and kind == "video"} for kind, codec in streams
            ],
        }
    )


@pytest.mark.parametrize(
    ("probe", "verdict"),
    [
        (_probe("mp3", ("audio", "mp3")), "yes"),
        (_probe("mp3", ("audio", "mp3"), ("video", "mjpeg"), attached=True), "yes"),  # cover art
        (_probe("mp4", ("video", "h264"), ("audio", "aac")), "yes"),
        (_probe("mp4", ("video", "av1")), "yes"),
        (_probe("mp4", ("video", "hevc"), ("audio", "aac")), "no"),
        (_probe("mp4", ("audio", "alac")), "no"),
        (_probe("webm", ("video", "vp8"), ("audio", "vorbis")), "yes"),
        (_probe("webm", ("video", "h264")), "no"),
        (_probe("ogg", ("audio", "flac")), "no"),
        (_probe("flac", ("audio", "flac")), "yes"),
        (_probe("wav", ("audio", "pcm_s24le")), "yes"),
        (_probe("wav", ("audio", "adpcm_ms")), "no"),
        (_probe("other", ("audio", "mp3")), "no"),
        (_probe("mp4", ("data", "bin_data")), "unknown"),
    ],
)
def test_playability_follows_the_allow_list(probe: MediaProbeOut, verdict: str) -> None:
    assert playability(probe)[0] == verdict
    assert playability(None)[0] == "unknown"


def test_the_allow_list_is_the_documented_one() -> None:
    assert set(PLAYABLE) == {"mp3", "mp4", "ogg", "webm", "flac", "wav"}
    assert PLAYABLE["mp4"]["video"] == {"h264", "av1"}
    assert PLAYABLE["webm"]["video"] == {"vp8", "vp9", "av1"}
    assert PLAYABLE["ogg"]["audio"] == PLAYABLE["webm"]["audio"] == {"opus", "vorbis"}


def test_the_media_settings_point_at_the_recordings_subdirectory() -> None:
    from specivo.core.constants import MEETING_MEDIA_SUBDIR

    assert (
        media_tools.MediaToolSettings.model_fields["media_input_dir"].default
        == f"{Settings.model_fields['attachment_upload_dir'].default}/{MEETING_MEDIA_SUBDIR}"
    )


def test_a_result_holds_data_exactly_when_it_is_ok() -> None:
    from pydantic import ValidationError

    for bad in (
        {"status": "ok"},
        {"status": "failed", "probe": {"streams": []}},
        {"status": "failed", "duration_ms": 5},
        {"status": "unavailable", "playable": "yes"},
    ):
        with pytest.raises(ValidationError):
            ProbeResult.model_validate(bad)


# ---------------------------------------------------------------------------
# The media worker's task, without the main settings
# ---------------------------------------------------------------------------


@pytest.fixture
def unisolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Probing allowed in this (not isolated) process, from *tmp_path*."""
    monkeypatch.setenv("MEDIA_ALLOW_UNISOLATED", "1")
    monkeypatch.setenv("MEDIA_INPUT_DIR", str(tmp_path))
    media_tools.reset_media_tools()
    return tmp_path


def test_the_task_refuses_names_that_are_not_stored_files(unisolated: Path) -> None:
    from specivo.tasks.media import probe

    for name in ("../../etc/passwd", "/etc/passwd", "x.mp3", "", "0f8fad5b-d9cb-469f-a165-70867728950e/../x"):
        assert probe(name) == {
            "status": "failed",
            "duration_ms": None,
            "probe": None,
            "playable": "unknown",
            "error": "invalid_name",
        }


def test_the_task_reports_a_missing_file(unisolated: Path) -> None:
    from specivo.tasks.media import probe

    assert probe("0f8fad5b-d9cb-469f-a165-70867728950e.mp3")["error"] == "file_missing"


def test_outside_the_isolated_worker_probing_needs_an_explicit_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.tasks import media

    monkeypatch.delenv("MEDIA_ALLOW_UNISOLATED", raising=False)
    monkeypatch.setattr(media, "MEDIA_WORKER", False)
    media_tools.reset_media_tools()
    result = media.probe("0f8fad5b-d9cb-469f-a165-70867728950e.mp3")
    assert (result["status"], result["error"]) == ("unavailable", "not_isolated")


def test_the_result_is_left_under_its_task_id(unisolated: Path) -> None:
    """The media worker writes its result to a ``media:*`` key; a main worker takes it (once)."""
    from specivo.tasks.media import write_result
    from specivo.tasks.meetings import take_result

    write_result("task-1", {"status": "failed", "error": "timeout"})
    assert take_result("task-1") == {"status": "failed", "error": "timeout"}
    assert take_result("task-1") is None


@needs_ffmpeg
def test_the_media_worker_probes_without_database_url_or_secret_key(media_dir: Path, tmp_path: Path) -> None:  # noqa: F811
    """The isolated worker gets only REDIS_URL: importing the tasks and probing must not need the main settings."""
    name = "0f8fad5b-d9cb-469f-a165-70867728950e.mp3"
    shutil.copy(make(media_dir, "mp3"), tmp_path / name)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "REDIS_URL": "redis://localhost:1/0",
        "SPECIVO_MEDIA_WORKER": "1",
        "MEDIA_INPUT_DIR": str(tmp_path),
        # Set by tests/conftest.py on a host without the sandbox (macOS); unset on Linux.
        **{k: v for k, v in os.environ.items() if k == "MEDIA_ALLOW_UNSANDBOXED"},
    }
    code = (
        "import json, specivo.tasks as t\n"
        "from specivo.tasks.media import probe\n"
        "assert t.MEDIA_WORKER\n"
        "assert t.celery_app.conf.result_backend is None\n"
        f"print(json.dumps(probe({name!r})))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    result = ProbeResult.model_validate_json(done.stdout.strip().splitlines()[-1])
    assert result.status == "ok" and result.playable == "yes"


def test_samples_module_lists_its_recipes() -> None:
    assert {"mp3", "m4a", "opus", "wav", "h264", "hevc", "vp9"} <= set(media_samples.RECIPES)


def test_an_oversized_result_is_refused_unread(unisolated: Path) -> None:
    """A compromised media worker cannot make a main worker load a huge value."""
    import redis

    from specivo.core.media_tools import RESULT_KEY
    from specivo.tasks import celery_app
    from specivo.tasks.meetings import MAX_RESULT_BYTES, take_result

    client = redis.Redis.from_url(str(celery_app.conf.broker_url))
    try:
        big = RESULT_KEY.format(task_id="big")
        client.set(big, b'{"status": "ok", "pad": "' + b"x" * (4 * MAX_RESULT_BYTES) + b'"}')
        assert take_result("big") == {"status": "failed", "error": "invalid_result"}
        assert not client.exists(big)
        forged_type = RESULT_KEY.format(task_id="list")
        client.rpush(forged_type, "{}")
        assert take_result("list") == {"status": "failed", "error": "invalid_result"}
        assert not client.exists(forged_type)
        deep = RESULT_KEY.format(task_id="deep")
        client.set(deep, "[" * 30000 + "]" * 30000)
        assert take_result("deep") == {"status": "failed", "error": "invalid_result"}
        client.set(RESULT_KEY.format(task_id="list-json"), "[1, 2]")
        assert take_result("list-json") == {"status": "failed", "error": "invalid_result"}
        assert take_result("missing") is None
    finally:
        client.close()


# ---------------------------------------------------------------------------
# The result carries no free text (the media worker's only way out)
# ---------------------------------------------------------------------------


def _ok(**probe: object) -> dict:
    return {"status": "ok", "duration_ms": 1000, "playable": "yes", "probe": {"container": "mp3", **probe}}


@pytest.mark.parametrize(
    "raw",
    [
        _ok(streams=[{"type": "audio", "codec": "secret-meeting-notes"}]),
        _ok(streams=[{"type": "audio", "codec": "aac" * 30}]),
        _ok(streams=[{"type": "audio", "codec": "aac", "profile": "Main; the board meets at 9"}]),
        _ok(streams=[{"type": "audio and some text", "codec": "aac"}]),
        _ok(container="mp3 with notes"),
        _ok(format_name="mp3,exfil"),
        _ok(ffprobe_version="7.1 the password is in the notes"),
        _ok(ffprobe_version="7" * 41),
        _ok(creation_time="2026-11-20T09:30:00+00:00 extra"),
        {"status": "failed", "error": "unreadable: Alex said the budget is 40k"},
        {"status": "failed", "error": "x" * 300},
    ],
)
def test_a_result_with_free_text_is_refused(raw: dict) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProbeResult.model_validate(raw)


def test_a_result_with_allow_listed_names_is_taken() -> None:
    result = ProbeResult.model_validate(
        _ok(
            container="mp4",
            format_name="mov,mp4,m4a,3gp,3g2,mj2",
            ffprobe_version="7.1.5-0+deb13u1",
            creation_time="2026-11-20T09:30:00+00:00",
            streams=[
                {"type": "video", "codec": "h264", "profile": "High"},
                {"type": "audio", "codec": "aac", "profile": "LC"},
                {"type": "data", "codec": "other"},
            ],
        )
    )
    assert result.probe is not None and [s.codec for s in result.probe.streams] == ["h264", "aac", "other"]


def test_normalise_keeps_only_allow_listed_names() -> None:
    raw = {
        "format": {"format_name": "mp3"},
        "streams": [
            {"codec_type": "audio", "codec_name": "mp3", "profile": "secret words"},
            {"codec_type": "audio", "codec_name": "made_up_codec", "profile": "LC"},
            {"codec_type": "nonsense", "codec_name": "aac"},
        ],
    }
    probe, _duration = normalise(raw, "7.1 with words")
    assert [(s.type, s.codec, s.profile) for s in probe.streams] == [
        ("audio", "mp3", None),
        ("audio", "other", "LC"),
        ("unknown", "aac", None),
    ]
    assert probe.ffprobe_version is None
    ProbeResult(status="ok", duration_ms=1, probe=probe, playable="yes")  # what the worker sends validates


def test_a_video_without_sound_fails_with_its_own_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(
        tmp_path,
        monkeypatch,
        'echo \'{"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}, "streams": [{"codec_type": "video", '
        '"codec_name": "h264"}]}\'',
    )
    assert probe_file(tmp_path / "any.mp4").error == "no_audio_stream"


def test_a_killed_ffprobe_is_not_a_verdict_on_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffprobe(tmp_path, monkeypatch, "kill -XCPU $$")
    assert probe_file(tmp_path / "any.mp3").error == "ffprobe_killed"


def test_the_main_side_check_reads_only_the_first_bytes(tmp_path: Path) -> None:
    from specivo.services.meeting_media_probe import _main_side_check
    from tests.fixtures import meeting_media as tiny

    media = tmp_path / "a.mp3"
    media.write_bytes(tiny.mp3())
    text = tmp_path / "b.mp3"
    text.write_bytes(b"Minutes of the weekly sync.\n" * 10)
    assert _main_side_check(media, "audio/mpeg") == "disagree"
    assert _main_side_check(text, "audio/mpeg") == "agree"
    assert _main_side_check(tmp_path / "gone.mp3", "audio/mpeg") == "missing"
