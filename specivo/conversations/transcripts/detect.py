"""Which parser reads a file when no format is given.

The first bytes decide when they are unambiguous: a ``WEBVTT`` header is
``vtt``, a JSON object is JSON, a SubRip block (an index line, then
``00:00:01,000 -->``) is ``srt``. Otherwise the extension decides (``.vtt``,
``.srt``, ``.json``, ``.txt``); a file without a name or without an extension
is ``plain``; any other extension is ``unknown_format``. JSON is
``speech-transcript`` when the top-level object says ``"format":
"speech-transcript"`` (whatever its ``version``: the parser refuses an unknown
one), ``specivo_json`` when it has ``passages``, else ``whisperx_json``.
"""

from __future__ import annotations

import re
from typing import Any

from specivo.conversations.transcripts.speech import FORMAT_NAME as SPEECH_FORMAT
from specivo.conversations.transcripts.speech import is_speech_transcript

FORMATS = ("vtt", "srt", "whisperx_json", "plain", "specivo_json", "speech-transcript")
# Not a format of its own: JSON whose shape picks the parser.
JSON_FAMILY = "json"

_EXTENSIONS = {".vtt": "vtt", ".srt": "srt", ".json": JSON_FAMILY, ".txt": "plain"}
_SRT_START = re.compile(r"[0-9]+[ \t]*\n[ \t]*[0-9]{1,7}:[0-9]{2}:[0-9]{2}[,.][0-9]{1,3}[ \t]*-->", re.ASCII)
_HEAD_CHARS = 4096


def _extension(filename: str | None) -> str | None:
    if not filename:
        return None
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return name[dot:].lower() if dot > 0 else ""


def detect(text: str, filename: str | None) -> str | None:
    """``vtt``, ``srt``, ``plain``, :data:`JSON_FAMILY`, or ``None`` when unknown."""
    head = text[:_HEAD_CHARS].lstrip()
    if head.startswith("WEBVTT"):
        return "vtt"
    if head.startswith("{"):
        return JSON_FAMILY
    if _SRT_START.match(head):
        return "srt"
    extension = _extension(filename)
    if extension is None or extension == "":
        return "plain"
    return _EXTENSIONS.get(extension)


def json_format(data: Any) -> str:
    """The JSON format of loaded data, by its ``format`` key, then by ``passages``."""
    if is_speech_transcript(data):
        return SPEECH_FORMAT
    if isinstance(data, dict) and "passages" in data:
        return "specivo_json"
    return "whisperx_json"
