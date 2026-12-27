"""How the words of a chat are stored: the one place of the chat's cleaning rule.

Transcripts have their own (:func:`specivo.conversations.transcripts.text.normalize`,
for spoken words cut into cues). Today a chat takes the same rule: control,
bidi and invisible characters are removed, and line breaks become spaces.
Whatever a chat should keep of what people typed is decided in :func:`clean`,
for messages and for the text of their attachments alike.
"""

from __future__ import annotations

from specivo.conversations.transcripts.text import normalize
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS


def clean(text: str) -> str:
    """The text of a message or an attachment as it is stored, of any length."""
    return normalize(text)


def clean_and_cut(text: str) -> tuple[str, bool]:
    """:func:`clean`, cut to a passage's length; whether it was cut."""
    kept = clean(text)
    if len(kept) <= TRANSCRIPT_MAX_PASSAGE_CHARS:
        return kept, False
    return kept[:TRANSCRIPT_MAX_PASSAGE_CHARS].rstrip(), True


def one_line(value: str | None, limit: int) -> str | None:
    """A name (of a person, a file, a thread) on one line, cut to *limit*; None when nothing is left of it."""
    return normalize(value or "")[:limit].rstrip() or None
