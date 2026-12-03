"""Which audio and video files a meeting accepts, told from their first bytes.

The client's ``Content-Type`` and file name never decide the type: a PDF
named ``call.mp3`` and sent as ``audio/mpeg`` is refused. :func:`sniff`
reads the container signature at the start of the file:

- MP3: an ``ID3`` tag, or an MPEG audio frame header (Layer I, II or III;
  the ADTS header of raw AAC has layer bits ``00`` and is not accepted);
- MP4: an ``ftyp`` box with a known brand; ``M4A``/``M4B``/``F4A`` are
  audio, the others video. QuickTime (``qt``) and 3GPP are not accepted;
- Ogg (``OggS``), WAV (``RIFF`` ... ``WAVE``);
- WebM: an EBML header whose ``DocType`` is ``webm`` (Matroska is not
  accepted).

MP4 and WebM files may hold audio only or video: the declared type picks
``audio/...`` or ``video/...`` within the sniffed container, nothing more.
Only the container is checked here; whether a browser can play the codecs
inside is read later from the file itself (ffprobe), never guessed in Python.
"""

from __future__ import annotations

from specivo.models.attachment import MEETING_CONTAINER

AUDIO_MPEG = "audio/mpeg"
AUDIO_MP4 = "audio/mp4"
AUDIO_OGG = "audio/ogg"
AUDIO_WAV = "audio/wav"
AUDIO_WEBM = "audio/webm"
VIDEO_MP4 = "video/mp4"
VIDEO_WEBM = "video/webm"

#: Every type a meeting's media file may have.
ALLOWED_MEDIA_TYPES: frozenset[str] = frozenset(
    {AUDIO_MPEG, AUDIO_MP4, AUDIO_OGG, AUDIO_WAV, AUDIO_WEBM, VIDEO_MP4, VIDEO_WEBM}
)

#: The extension a stored file gets, by type (the client's file name is not used on disk).
EXTENSIONS: dict[str, str] = {
    AUDIO_MPEG: ".mp3",
    AUDIO_MP4: ".m4a",
    AUDIO_OGG: ".ogg",
    AUDIO_WAV: ".wav",
    AUDIO_WEBM: ".webm",
    VIDEO_MP4: ".mp4",
    VIDEO_WEBM: ".webm",
}

#: How many leading bytes :func:`sniff` needs at most (the WebM DocType may sit a little way in).
SNIFF_BYTES = 4096

_MP4_AUDIO_BRANDS = frozenset({b"M4A ", b"M4B ", b"F4A "})
_MP4_VIDEO_BRANDS = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso3",
        b"iso4",
        b"iso5",
        b"iso6",
        b"iso7",
        b"iso8",
        b"iso9",
        b"mp41",
        b"mp42",
        b"avc1",
        b"av01",
        b"dash",
        b"mmp4",
        b"M4V ",
        b"M4VH",
        b"M4VP",
        b"f4v ",
        b"MSNV",
    }
)
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
# The DocType element (ID 0x4282) with a one-byte size of 4 and the value "webm".
_WEBM_DOCTYPE = b"\x42\x82\x84webm"


def _is_mpeg_audio_frame(head: bytes) -> bool:
    """An MPEG-1/2/2.5 audio frame header of Layer I, II or III with a valid bitrate and sample rate."""
    if len(head) < 4 or head[0] != 0xFF or (head[1] & 0xE0) != 0xE0:
        return False
    version = (head[1] >> 3) & 0x03
    layer = (head[1] >> 1) & 0x03
    bitrate = (head[2] >> 4) & 0x0F
    sample_rate = (head[2] >> 2) & 0x03
    return version != 0x01 and layer != 0x00 and bitrate not in (0x00, 0x0F) and sample_rate != 0x03


def _mp4(head: bytes, declared: str) -> str | None:
    if head[4:8] != b"ftyp":
        return None
    brand = head[8:12]
    if brand in _MP4_AUDIO_BRANDS:
        return AUDIO_MP4
    if brand in _MP4_VIDEO_BRANDS:
        return AUDIO_MP4 if declared == AUDIO_MP4 else VIDEO_MP4
    return None


def _mp3(head: bytes, _declared: str) -> str | None:
    return AUDIO_MPEG if head.startswith(b"ID3") or _is_mpeg_audio_frame(head) else None


def _ogg(head: bytes, _declared: str) -> str | None:
    return AUDIO_OGG if head.startswith(b"OggS") else None


def _wav(head: bytes, _declared: str) -> str | None:
    return AUDIO_WAV if head.startswith(b"RIFF") and head[8:12] == b"WAVE" else None


def _webm(head: bytes, declared: str) -> str | None:
    if not head.startswith(_EBML_MAGIC) or _WEBM_DOCTYPE not in head[:SNIFF_BYTES]:
        return None
    return AUDIO_WEBM if declared == AUDIO_WEBM else VIDEO_WEBM


_SNIFFERS = (_mp4, _mp3, _ogg, _wav, _webm)


def sniff(head: bytes, declared: str | None = None) -> str | None:
    """The media type of a file starting with *head*, or None when it is not an accepted audio or video file.

    *declared* (the client's type, parameters ignored) only chooses between
    the audio and the video type of the container the bytes show.
    """
    wanted = (declared or "").split(";", 1)[0].strip().lower()
    for sniffer in _SNIFFERS:
        found = sniffer(head, wanted)
        if found is not None:
            return found
    return None


def served_as(container_type: str, stored_type: str) -> tuple[str, str]:
    """The ``Content-Type`` and ``Content-Disposition`` type a stored attachment is served with.

    Other files: their stored type, always as a download (``attachment``), so
    a browser never renders one inline. A meeting's recording: inline, with
    the type sniffed from its content at upload, never one from its name or
    the client; a stored type that is not an allowed media type (only after a
    bug or a hand edit) is served as ``application/octet-stream``, as a download.
    """
    if container_type != MEETING_CONTAINER:
        return stored_type, "attachment"
    if stored_type in ALLOWED_MEDIA_TYPES:
        return stored_type, "inline"
    return "application/octet-stream", "attachment"
