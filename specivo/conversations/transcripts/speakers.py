"""Speaker labels written into the text: ``Name: text`` and ``[Name] text``.

**What counts as a name.** The text before the first colon is a name when the
colon is followed by whitespace or ends the line (so ``https://`` and
``3:15`` never split), and the name

* is 1 to 80 characters long (:data:`TRANSCRIPT_MAX_NAME_PREFIX_CHARS`) and at
  most five words;
* starts with a letter;
* holds only letters (with their combining marks, so Thai names work), digits,
  spaces and ``. ' ’ - _ ( ) &``;
* uses a dot only after an initial or a short abbreviation of at most three
  letters (``J. Smith``, ``Dr. Lee``), so ``Well. I think: yes`` is text.

**Cue formats (WebVTT, SubRip).** Prefixes are a file-wide convention: they
become speakers only when at least two cues carry a valid prefix, or when every
cue does. A lone ``Note: this is fine`` among unlabelled cues stays text; in a
file of ``Name: text`` cues the same cue gets the speaker ``Note``. A cue that
already has a voice tag keeps it and is not searched for a prefix.

**Plain text.** Every line is checked on its own: a line with a name starts a
new passage, a line without one continues the passage above.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

from specivo.conversations.transcripts.result import RawCue
from specivo.core.constants import TRANSCRIPT_MAX_NAME_PREFIX_CHARS

_MAX_NAME_WORDS = 5
_MAX_ABBREVIATION = 3
_NAME_PUNCTUATION = frozenset(" .'\u2019-_()&")
_BRACKET_NAME = re.compile(rf"\[([^\[\]\n]{{1,{TRANSCRIPT_MAX_NAME_PREFIX_CHARS}}})\][ \t]*(.*)", re.DOTALL)
_MIN_PREFIXED_CUES = 2


def is_name(name: str) -> bool:
    """True when ``name`` passes the rule in the module docstring."""
    if not name or len(name) > TRANSCRIPT_MAX_NAME_PREFIX_CHARS or not name[0].isalpha():
        return False
    words = name.split()
    if len(words) > _MAX_NAME_WORDS:
        return False
    if not all(_is_name_char(ch) for ch in name):
        return False
    return all(_dots_ok(word) for word in words)


def _is_name_char(ch: str) -> bool:
    return ch.isalnum() or ch in _NAME_PUNCTUATION or unicodedata.category(ch) in ("Mn", "Mc")


def _dots_ok(word: str) -> bool:
    if "." not in word:
        return True
    parts = word.split(".")
    return all(len(part) <= _MAX_ABBREVIATION for part in parts[:-1])


def split_colon_prefix(text: str) -> tuple[str, str] | None:
    """``(name, rest)`` when ``text`` starts with ``Name:``, else ``None``."""
    head = text.lstrip()
    colon = head.find(":", 0, TRANSCRIPT_MAX_NAME_PREFIX_CHARS + 2)
    if colon <= 0 or "\n" in head[:colon]:
        return None
    after = head[colon + 1 : colon + 2]
    if after and not after.isspace():
        return None
    name = " ".join(head[:colon].split())
    if not is_name(name):
        return None
    return name, head[colon + 1 :].strip()


def split_bracket_prefix(text: str) -> tuple[str, str] | None:
    """``(name, rest)`` when ``text`` starts with ``[Name]``, else ``None``."""
    match = _BRACKET_NAME.match(text.lstrip())
    if match is None:
        return None
    name = " ".join(match.group(1).split())
    return (name, match.group(2)) if is_name(name) else None


def apply_prefix_speakers(cues: Sequence[RawCue], *, brackets: bool = False) -> None:
    """Move ``Name:`` (and, with ``brackets``, ``[Name]``) prefixes into ``speaker``.

    Applies the file-wide rule from the module docstring, in place.
    """
    candidates: list[tuple[RawCue, tuple[str, str]]] = []
    unlabelled = 0
    for cue in cues:
        if cue.speaker is not None:
            continue
        unlabelled += 1
        split = split_colon_prefix(cue.text) or (split_bracket_prefix(cue.text) if brackets else None)
        if split is not None:
            candidates.append((cue, split))
    if not candidates or (len(candidates) < _MIN_PREFIXED_CUES and len(candidates) < unlabelled):
        return
    for cue, (name, rest) in candidates:
        cue.speaker = name
        cue.text = rest
