"""Tiny media files for the meeting media tests, built in code (no binary files in the repository).

Each carries the real container signature at its start, which is all the
upload checks (``specivo.services.meeting_media_types``); the WAV file is a
complete one written by the standard library.
"""

from __future__ import annotations

import io
import random
import wave

# Seeded, so parametrised tests collect the same ids on every xdist worker.
_RANDOM = random.Random(20261203)


def _noise(size: int) -> bytes:
    return _RANDOM.randbytes(size)


# An MPEG-1 Layer III frame header: 128 kbit/s, 44.1 kHz, no padding: 417 bytes a frame.
MP3_FRAME_HEADER = b"\xff\xfb\x90\x64"
MP3_FRAME_BYTES = 417


def mp3(size: int = 4 * MP3_FRAME_BYTES, *, id3: bool = True) -> bytes:
    """An MP3 of about *size* bytes: an ID3v2 tag (optional) and frames with random payloads."""
    head = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + b"\x00" * 10 if id3 else b""
    frames = bytearray(head)
    while len(frames) < size:
        frames += MP3_FRAME_HEADER + _noise(MP3_FRAME_BYTES - 4)
    return bytes(frames[:size]) if len(frames) > size else bytes(frames)


def mp4(brand: bytes = b"isom") -> bytes:
    """An ``ftyp`` box with *brand* and a ``free`` box."""
    ftyp = b"\x00\x00\x00\x18ftyp" + brand + b"\x00\x00\x02\x00" + brand + b"mp41"
    return ftyp + b"\x00\x00\x00\x10free" + _noise(8)


def ogg() -> bytes:
    return b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x1eOpusHead" + _noise(32)


def wav() -> bytes:
    """A real 0.1 s mono 8 kHz PCM WAV file."""
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(8000)
        handle.writeframes(b"\x00\x00" * 800)
    return out.getvalue()


def ebml(doctype: bytes = b"webm") -> bytes:
    """An EBML header with *doctype* (``webm`` or ``matroska``) and a little payload."""
    body = (
        b"\x42\x86\x81\x01"  # EBMLVersion 1
        b"\x42\xf7\x81\x01"  # EBMLReadVersion 1
        b"\x42\xf2\x81\x04"  # EBMLMaxIDLength 4
        b"\x42\xf3\x81\x08"  # EBMLMaxSizeLength 8
        + b"\x42\x82"
        + bytes([0x80 | len(doctype)])
        + doctype
        + b"\x42\x87\x81\x04"  # DocTypeVersion 4
        b"\x42\x85\x81\x02"  # DocTypeReadVersion 2
    )
    return b"\x1a\x45\xdf\xa3" + bytes([0x80 | len(body)]) + body + _noise(32)


def pdf() -> bytes:
    return b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"


#: Valid MP3 (an ID3 tag, then frames) whose tag holds an HTML page: a browser sniffing it could take it for HTML.
def mp3_html_polyglot() -> bytes:
    html = b"<html><body><script>document.title='pwned'</script></body></html>"
    tag = b"ID3\x04\x00\x00\x00\x00\x00" + bytes([len(html)]) + html
    return tag + mp3(4 * MP3_FRAME_BYTES, id3=False)


#: HTML first, MP3 frames after it: not an MP3 by its first bytes.
def html_then_mp3() -> bytes:
    return b"<!DOCTYPE html><html><script>alert(1)</script></html>" + mp3(4 * MP3_FRAME_BYTES, id3=False)
