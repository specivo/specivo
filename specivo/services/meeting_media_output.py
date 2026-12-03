"""Take a converted recording from the media worker's output directory: copy it into place, then check it.

The media worker is not trusted. Its result only says that a file is there;
this module, on the main side, decides whether it is one:

- the file is opened inside ``<MEDIA_OUTPUT_DIR>/<task id>/`` without
  following a link (neither the directory nor the file), must be a regular
  file, and may be no larger than the bound for the recording's duration
  (``specivo.schemas.media_convert.output_limit``);
- it is copied (never moved or linked) into an upload file of the
  attachments directory, hashed on the way, so what is checked and stored is
  our own copy, which the media worker cannot reach;
- the copy is read again as Ogg (:func:`check_ogg_opus`, pure Python, no
  native parser on this side): one logical stream, ``OpusHead`` then
  ``OpusTags`` with no tags but ffmpeg's encoder name, page sequence numbers
  without gaps, an end of stream and nothing after it. That is an Opus
  file with no other stream, video included, and no metadata;
- its duration, from the last granule position, must fit the recording's
  as probed (:func:`duration_matches`), which also catches a cut-off file.
  Without a probed duration only the size cap applies.

Whatever happens, the task's output directory is removed
(:func:`remove_output_dir`). Page checksums are not verified here (the
browser's decoder does, and a bad page is skipped there).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path

from specivo.schemas.media_convert import OPUS_SAMPLE_RATE, OUTPUT_NAME, output_limit
from specivo.services.media_convert import task_output_dir

logger = logging.getLogger(__name__)

_PAGE_HEADER = struct.Struct("<4sBBqIIIB")
_CAPTURE = b"OggS"
_BOS, _EOS, _CONTINUED = 0x02, 0x04, 0x01
#: Tags ffmpeg writes even with ``-map_metadata -1`` (its encoder's name); any other tag refuses the file.
ALLOWED_TAGS = frozenset({"encoder"})
_MAX_TAGS = 4
#: The vendor string and encoder name ffmpeg writes in bit-exact mode ("Lavf", "Lavc libopus").
_VENDOR = re.compile(rb"Lavf[0-9.]*|ffmpeg")
_ENCODER = re.compile(rb"Lavc[0-9.]* libopus")
#: Pages per byte of file: ffmpeg writes pages of about a second (kilobytes); a file of tiny pages is refused.
_MIN_BYTES_PER_PAGE = 256
_MAX_TAG_BYTES = 256
_COPY_CHUNK = 1024 * 1024


class InvalidOutput(Exception):  # noqa: N818 - a refusal with a fixed code, not an error of ours
    """The converted file is refused; ``code`` says why (stored as the conversion's failure)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class OpusInfo:
    """What :func:`check_ogg_opus` read: channels, and the duration in milliseconds."""

    channels: int
    duration_ms: int


@dataclass
class ImportedOutput:
    """A checked copy of the converted file, as an upload file in the attachments directory."""

    path: Path
    sha256: str
    filesize: int
    duration_ms: int


def duration_tolerance_ms(reference_ms: int) -> int:
    """How far the converted file's duration may be from the recording's: 1 s or 2 %, whichever is more."""
    return max(1000, reference_ms // 50)


def duration_matches(duration_ms: int, reference_ms: int) -> bool:
    """Whether a copy of *duration_ms* fits a recording of *reference_ms* (the container's duration).

    Never longer than the recording (plus :func:`duration_tolerance_ms`); it
    may be up to 10 % shorter, since a video's sound often starts later or
    ends earlier than its picture. A copy cut off or made of a few good frames
    of a broken file is much shorter.
    """
    tolerance = duration_tolerance_ms(reference_ms)
    return reference_ms * 9 // 10 - tolerance <= duration_ms <= reference_ms + tolerance


def remove_output_dir(base: Path, task_id: str) -> None:
    """Remove the output directory of *task_id* and whatever is in it (never following a link)."""
    out_dir = task_output_dir(base, task_id)
    if out_dir is None:
        return
    try:
        if out_dir.is_symlink():
            out_dir.unlink()
        elif out_dir.exists():
            shutil.rmtree(out_dir)
    except OSError as exc:
        logger.warning("Could not remove a conversion output directory: %s", type(exc).__name__)


def sweep_output_dirs(base: Path, older_than: float) -> int:
    """Remove task output directories last changed before *older_than* (a timestamp); how many."""
    if not base.is_dir():
        return 0
    removed = 0
    for entry in base.iterdir():
        try:
            if entry.lstat().st_mtime >= older_than or task_output_dir(base, entry.name) is None:
                continue
        except OSError:
            continue
        remove_output_dir(base, entry.name)
        removed += 1
    return removed


def _open_output(base: Path, task_id: str) -> int:
    out_dir = task_output_dir(base, task_id)
    if out_dir is None:
        raise InvalidOutput("invalid_task")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        dir_fd = os.open(out_dir, flags | os.O_DIRECTORY)
    except OSError:
        raise InvalidOutput("output_missing") from None
    try:
        return os.open(OUTPUT_NAME, flags | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    except OSError:
        raise InvalidOutput("output_missing") from None
    finally:
        os.close(dir_fd)


def _copy(fd: int, target: Path, limit: int) -> tuple[str, int]:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise InvalidOutput("output_not_a_file")
    if info.st_size == 0:
        raise InvalidOutput("empty_output")
    if info.st_size >= limit:
        raise InvalidOutput("output_too_large")
    digest = hashlib.sha256()
    copied = 0
    with os.fdopen(fd, "rb", closefd=False) as source, target.open("xb") as sink:
        while chunk := source.read(_COPY_CHUNK):
            copied += len(chunk)
            if copied >= limit:
                raise InvalidOutput("output_too_large")
            digest.update(chunk)
            sink.write(chunk)
        sink.flush()
        os.fsync(sink.fileno())
    return digest.hexdigest(), copied


def import_output(base: Path, task_id: str, upload_dir: Path, reference_ms: int | None) -> ImportedOutput:
    """Copy and check the converted file of *task_id* (see the module docstring); raises :class:`InvalidOutput`.

    *reference_ms* is the recording's duration: it bounds the size and must
    match the copy's. The copy is ``.media-<uuid>.part`` in *upload_dir*,
    which the stale upload sweep removes if the caller never takes it.
    """
    limit = output_limit(reference_ms)
    fd = _open_output(base, task_id)
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = upload_dir / f".media-{uuid.uuid4().hex}.part"
    try:
        digest, size = _copy(fd, target, limit)
        info = check_ogg_opus(target)
        if reference_ms is not None and not duration_matches(info.duration_ms, reference_ms):
            raise InvalidOutput("duration_mismatch")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        os.close(fd)
    return ImportedOutput(path=target, sha256=digest, filesize=size, duration_ms=info.duration_ms)


# ---------------------------------------------------------------------------
# Ogg Opus
# ---------------------------------------------------------------------------


@dataclass
class _Page:
    flags: int
    granule: int
    serial: int
    sequence: int
    segments: bytes
    body: bytes


def _read_page(handle) -> _Page | None:
    header = handle.read(_PAGE_HEADER.size)
    if not header:
        return None
    if len(header) < _PAGE_HEADER.size:
        raise InvalidOutput("ogg_truncated")
    capture, version, flags, granule, serial, sequence, _crc, count = _PAGE_HEADER.unpack(header)
    if capture != _CAPTURE or version != 0 or flags & ~0x07:
        raise InvalidOutput("not_ogg")
    segments = handle.read(count)
    body = handle.read(sum(segments))
    if len(segments) < count or len(body) < sum(segments):
        raise InvalidOutput("ogg_truncated")
    return _Page(flags, granule, serial, sequence, segments, body)


def _first_packet(page: _Page) -> bytes:
    """The packet that starts *page* and ends on it (a header packet must)."""
    size = 0
    for lacing in page.segments:
        size += lacing
        if lacing < 255:
            return page.body[:size]
    raise InvalidOutput("opus_header_split")


def _opus_head(page: _Page) -> tuple[int, int]:
    """Channels and pre-skip from the identification header, which the first page must hold alone."""
    if not page.flags & _BOS or page.flags & _CONTINUED:
        raise InvalidOutput("opus_head_missing")
    packet = _first_packet(page)
    if len(packet) < 19 or not packet.startswith(b"OpusHead") or len(packet) != len(page.body):
        raise InvalidOutput("opus_head_missing")
    version, channels, pre_skip, _rate, _gain, family = struct.unpack("<BBHIhB", packet[8:19])
    if version >> 4 != 0 or not 1 <= channels <= 2 or family != 0:
        raise InvalidOutput("opus_head_invalid")
    return channels, pre_skip


def _header_packet(page: _Page, magic: bytes, code: str) -> bytes:
    """The header packet *magic* that fills *page* alone (not the first page, not continued)."""
    if page.flags & (_BOS | _CONTINUED):
        raise InvalidOutput(code)
    packet = _first_packet(page)
    if not packet.startswith(magic) or len(packet) != len(page.body):
        raise InvalidOutput(code)
    return packet


def _comments(packet: bytes) -> tuple[bytes, list[bytes]]:
    """The vendor string and comments of an ``OpusTags`` packet, which must end right after the last one."""
    try:
        (vendor_length,) = struct.unpack_from("<I", packet, 8)
        if vendor_length > _MAX_TAG_BYTES:
            raise InvalidOutput("metadata_present")
        vendor = packet[12 : 12 + vendor_length]
        offset = 12 + vendor_length
        (count,) = struct.unpack_from("<I", packet, offset)
        offset += 4
        if count > _MAX_TAGS:
            raise InvalidOutput("metadata_present")
        comments = []
        for _ in range(count):
            (length,) = struct.unpack_from("<I", packet, offset)
            if length > _MAX_TAG_BYTES or offset + 4 + length > len(packet):
                raise InvalidOutput("metadata_present")
            comments.append(packet[offset + 4 : offset + 4 + length])
            offset += 4 + length
    except struct.error:
        raise InvalidOutput("opus_tags_invalid") from None
    if offset != len(packet):  # no padding or anything else after the comments
        raise InvalidOutput("metadata_present")
    return vendor, comments


def _opus_tags(page: _Page) -> None:
    """The comment header: ffmpeg's vendor string and no tag but its encoder's name (:data:`ALLOWED_TAGS`)."""
    vendor, comments = _comments(_header_packet(page, b"OpusTags", "opus_tags_missing"))
    if not _VENDOR.fullmatch(vendor):
        raise InvalidOutput("metadata_present")
    for comment in comments:
        key, _sep, value = comment.partition(b"=")
        if key.decode("ascii", "replace").lower() not in ALLOWED_TAGS or not _ENCODER.fullmatch(value):
            raise InvalidOutput("metadata_present")


def _follows(page: _Page, previous: _Page, serial: int) -> None:
    """*page* continues the one logical stream right after *previous*."""
    if page.serial != serial or page.flags & _BOS:
        raise InvalidOutput("extra_stream")
    if page.sequence != previous.sequence + 1:
        raise InvalidOutput("ogg_sequence_gap")
    if previous.flags & _EOS:
        raise InvalidOutput("data_after_end")


def check_ogg_opus(path: Path) -> OpusInfo:
    """Read *path* as Ogg Opus (see the module docstring); raises :class:`InvalidOutput` for anything else."""
    with path.open("rb") as handle:
        first = _read_page(handle)
        if first is None:
            raise InvalidOutput("empty_output")
        channels, pre_skip = _opus_head(first)
        second = _read_page(handle)
        if second is None:
            raise InvalidOutput("opus_tags_missing")
        _follows(second, first, first.serial)
        _opus_tags(second)
        last = second
        pages, most = 2, path.stat().st_size // _MIN_BYTES_PER_PAGE + 8
        while (page := _read_page(handle)) is not None:
            _follows(page, last, first.serial)
            last = page
            pages += 1
            if pages > most:
                raise InvalidOutput("too_many_pages")
    if not last.flags & _EOS or last is second:
        raise InvalidOutput("ogg_truncated")
    samples = last.granule - pre_skip
    if samples <= 0:
        raise InvalidOutput("empty_output")
    return OpusInfo(channels=channels, duration_ms=samples * 1000 // OPUS_SAMPLE_RATE)
