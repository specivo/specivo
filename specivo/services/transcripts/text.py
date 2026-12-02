"""Text clean-up: cue markup, entities, control characters, whitespace, long passages.

Only the markup that subtitle formats define is stripped: the WebVTT cue tags
(``<c>``, ``<i>``, ``<b>``, ``<u>``, ``<v>``, ``<lang>``, ``<ruby>``, ``<rt>``,
timestamp tags, also self-closing) and, in SubRip, ``<i>``, ``<b>``, ``<u>``,
``<s>``, ``<font>`` and ``{\\an8}``-style overrides.
Anything else that looks like a tag, ``<script>`` for example, is ordinary
text: passages are plain text and are always rendered escaped.
"""

from __future__ import annotations

import html
import re
import unicodedata

_TIMESTAMP_TAG = r"<[0-9]{1,7}:[0-9:.]{4,12}>"
VTT_TAGS = re.compile(r"</?(?:c|i|b|u|v|lang|ruby|rt)(?:[./\s][^<>]*)?>|" + _TIMESTAMP_TAG, re.IGNORECASE | re.ASCII)
SRT_TAGS = re.compile(
    r"</?(?:c|i|b|u|s|v|font)(?:[./\s][^<>]*)?>|\{\\[^{}]{0,200}\}|" + _TIMESTAMP_TAG, re.IGNORECASE | re.ASCII
)
_VOICE = re.compile(r"<v(?:\.[^\s<>]*)?[ \t]([^<>]*)>", re.IGNORECASE | re.ASCII)
_VOICE_TAG = re.compile(r"</?v(?:[.\s][^<>]*)?>", re.IGNORECASE | re.ASCII)

# Removed: C0 and C1 controls, bidi marks and embedding, override and isolate
# controls, invisible format characters (zero width space, word joiner, BOM;
# ZWJ and ZWNJ stay, scripts and emoji need them), and lone surrogates that
# JSON escapes can produce and UTF-8 cannot store. Whitespace controls become
# spaces first.
_REMOVED_CODEPOINTS = (
    *range(0x20),
    *range(0x7F, 0xA0),
    0x061C,
    0x180E,
    0x200B,
    0x200E,
    0x200F,
    *range(0x202A, 0x202F),
    *range(0x2060, 0x2065),
    *range(0x2066, 0x206A),
    0xFEFF,
    *range(0xD800, 0xE000),
)
_REMOVED: dict[int, str | None] = dict.fromkeys(_REMOVED_CODEPOINTS)
_REMOVED.update({ord(ch): " " for ch in "\t\n\v\f\r\x85"})

_MAX_STRIP_PASSES = 8

_SENTENCE_END = re.compile(r"[.!?。！？…](?=\s)")


def strip_tags(text: str, pattern: re.Pattern[str]) -> tuple[str, int]:
    """Remove the cue tags ``pattern`` matches; return the text and how many went.

    Removing a tag can join the text around it into a new one (``<<i>i>``), so
    this repeats until nothing changes, at most :data:`_MAX_STRIP_PASSES` times;
    text still holding a tag after that loses its ``<`` characters.
    Tags written as entities (``&lt;i&gt;``) are decoded later and stay text.
    """
    total = 0
    for _ in range(_MAX_STRIP_PASSES):
        text, removed = pattern.subn("", text)
        total += removed
        if not removed:
            return text, total
    # Still nested after the last pass: only crafted input gets here. Dropping
    # every "<" leaves no tag behind without another pass per nesting level.
    return text.replace("<", ""), total


def take_voice(text: str) -> tuple[str | None, str]:
    """The speaker of the first WebVTT voice span and the text without voice tags."""
    match = _VOICE.search(text)
    speaker = normalize(html.unescape(match.group(1))) if match else None
    return speaker or None, _VOICE_TAG.sub("", text)


def unescape(text: str) -> str:
    """Decode character references (``&amp;``, ``&lt;``); the result is literal text."""
    return html.unescape(text) if "&" in text else text


def normalize(text: str) -> str:
    """Drop control characters and collapse whitespace to single spaces."""
    return " ".join(text.translate(_REMOVED).split())


def split_long(text: str, limit: int) -> list[str]:
    """Split ``text`` into pieces of at most ``limit`` characters.

    Each cut is after the last sentence end (``. ! ?`` and their CJK forms or
    ``…`` before a space) that fits, else at the last space, else at the limit
    (moved back off a combining mark so Thai and other scripts stay whole).
    """
    pieces: list[str] = []
    begin = 0
    while len(text) - begin > limit:
        window = text[begin : begin + limit + 1]
        cut = begin + _cut_point(window, limit)
        pieces.append(text[begin:cut].rstrip())
        begin = cut
        while begin < len(text) and text[begin].isspace():
            begin += 1
    pieces.append(text[begin:])
    return [piece for piece in pieces if piece]


def _cut_point(window: str, limit: int) -> int:
    """Where to cut ``window`` (``limit + 1`` characters of the text)."""
    sentence_end = 0
    for match in _SENTENCE_END.finditer(window):
        if match.end() <= limit:
            sentence_end = match.end()
    if sentence_end > 0:
        return sentence_end
    space = window.rfind(" ", 1, limit + 1)
    if space > 0:
        return space
    cut = limit
    while cut > limit // 2 and unicodedata.category(window[cut])[0] == "M":
        cut -= 1
    return cut
