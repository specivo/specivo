"""Keep ``@login`` in text from other people from becoming a mention.

The mention matcher (``MentionService.parse_mentions``) reads ``@`` followed
by login characters. Text written outside Specivo (a GitHub issue, a quoted
mail) may name logins that happen to be Specivo users; a zero-width space
after the ``@`` keeps the ``@`` visible and breaks the match.

- :func:`neutralise_mentions` puts the zero-width space after every ``@``,
  code included. Copying ``@decorator`` from such text carries the character.
- :func:`neutralise_quoted_mentions` does it only on Markdown quote lines
  (``> ...``), for a mail reply whose own text may mention people.
- :func:`strip_format_characters` removes zero-width and other format
  characters (Unicode category ``Cf``), so a comparison of old and new text
  sees an ``@login`` that an editor turned back into a mention by dropping the
  zero-width space as already there, not as new.
"""

from __future__ import annotations

import re
import unicodedata

#: What goes after the ``@``.
ZERO_WIDTH_SPACE = "​"

_AT_NOT_NEUTRALISED = re.compile("@(?!" + ZERO_WIDTH_SPACE + ")")


def neutralise_mentions(text: str) -> str:
    """*text* with a zero-width space after every ``@`` that has none yet."""
    return _AT_NOT_NEUTRALISED.sub("@" + ZERO_WIDTH_SPACE, text)


def neutralise_quoted_mentions(text: str) -> str:
    """*text* with :func:`neutralise_mentions` applied to its Markdown quote lines only."""
    return "\n".join(neutralise_mentions(line) if line.lstrip().startswith(">") else line for line in text.split("\n"))


def strip_format_characters(text: str) -> str:
    """*text* without format characters (zero-width spaces and joiners, bidi controls, ...)."""
    if text.isascii():
        return text
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
