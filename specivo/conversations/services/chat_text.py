"""How the words of a chat are stored: the one place of the chat's cleaning rule.

Transcripts have their own (:func:`specivo.conversations.transcripts.text.normalize`,
for spoken words cut into cues, always on one line). A chat keeps the line
breaks people typed, and one empty line where they left any number of them;
within a line the same rule counts: control, bidi and invisible characters
are removed, and white space becomes one space. :func:`clean` decides it for
messages and for the text of their attachments alike. Names stay on one line
(:func:`one_line`).

Whatever prints messages as lines (``Name: text`` in an export, a prompt or
an answer to an agent) has to indent or fence each of them: a line of a
message can look like the next message of somebody else.
"""

from __future__ import annotations

import re

from specivo.conversations.transcripts.text import normalize
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS

#: What ends a line: the platforms send any of these.
_LINE_END = re.compile("\r\n|[\n\r\v\f\x85\u2028\u2029]")
_EMPTY_LINES = re.compile(r"\n{3,}")


def clean(text: str) -> str:
    """The text of a message or an attachment as it is stored, of any length."""
    lines = "\n".join(normalize(line) for line in _LINE_END.split(text))
    return _EMPTY_LINES.sub("\n\n", lines).strip("\n")


def clean_and_cut(text: str) -> tuple[str, bool]:
    """:func:`clean`, cut to a passage's length; whether it was cut."""
    kept = clean(text)
    if len(kept) <= TRANSCRIPT_MAX_PASSAGE_CHARS:
        return kept, False
    return kept[:TRANSCRIPT_MAX_PASSAGE_CHARS].rstrip(), True


def one_line(value: str | None, limit: int) -> str | None:
    """A name (of a person, a file, a thread) on one line, cut to *limit*; None when nothing is left of it."""
    return normalize(value or "")[:limit].rstrip() or None
