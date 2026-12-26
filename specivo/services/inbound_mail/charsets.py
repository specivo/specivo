"""Text from mail, made safe to store: the charsets mail may use, and no lone surrogates.

Two ways sender bytes become text a database cannot store:

- :mod:`email` reads raw 8-bit header bytes as lone surrogates
  (``surrogateescape``); :func:`from_wire` turns them back into UTF-8 text
  (RFC 6532 headers) and replaces what is not UTF-8.
- An RFC 2047 encoded word or a MIME part names its charset, and Python knows
  codecs that are not mail charsets at all (``unicode_escape`` builds any code
  point, a lone surrogate included; ``idna``, ``punycode``, ``rot13``).
  :func:`mail_codec` allows only the charsets mail really uses; text in any
  other is kept undecoded.

:func:`strip_surrogates` is the last line for text decoded any other way.
Shared by header reading here and by body text extraction.
"""

from __future__ import annotations

import codecs
import re

#: Python codec names (as :func:`codecs.lookup` reports them) of the charsets mail uses.
MAIL_CODECS = frozenset(
    {
        "ascii",
        "utf-8",
        *(f"iso8859-{n}" for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16)),
        *(
            f"cp{n}"
            for n in (437, 850, 852, 866, 874, 932, 936, 949, 950, 1250, 1251, 1252, 1253, 1254, 1255, 1256, 1257, 1258)
        ),
        "koi8-r",
        "koi8-u",
        "mac-roman",
        "tis-620",
        "gb2312",
        "gbk",
        "gb18030",
        "big5",
        "big5hkscs",
        "shift_jis",
        "euc_jp",
        "iso2022_jp",
        "iso2022_jp_2",
        "euc_kr",
        "iso2022_kr",
    }
)

_SURROGATES = re.compile("[\ud800-\udfff]")

#: ASCII white space, the only characters a machine-readable header is split on.
ASCII_SPACE = re.compile(r"[ \t\r\n]+")
#: Characters that make a machine-readable header value unreadable: controls other than
#: folding white space, white space outside ASCII (``str.split`` would split on it, a mail
#: server would not), zero-width and bidi marks, and U+FFFD (what the header view puts there).
UNREADABLE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\xa0\u061c\u1680\u2000-\u200f\u2028-\u202f"
    "\u205f-\u2064\u2066-\u206f\u3000\ufeff\ufffd]"
)


def mail_codec(charset: str | None) -> str | None:
    """The Python codec for the mail charset *charset*, or None when it is unknown or not a mail charset."""
    if not charset:
        return None
    try:
        name = codecs.lookup(charset.strip().lower()).name
    except LookupError, ValueError:
        return None
    return name if name in MAIL_CODECS else None


def strip_surrogates(text: str) -> str:
    """*text* with every lone surrogate replaced by U+FFFD."""
    return _SURROGATES.sub("�", text)


def from_wire(text: str) -> str:
    """Text :mod:`email` read from raw bytes, with its escaped 8-bit bytes decoded as UTF-8 (or U+FFFD)."""
    try:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeEncodeError:
        return strip_surrogates(text)


def decode_bytes(data: bytes, charset: str | None, *, fallback: str = "utf-8") -> str:
    """*data* decoded in *charset* when it is a mail charset, else in *fallback*; never fails, never a surrogate."""
    codec = mail_codec(charset) or fallback
    return strip_surrogates(data.decode(codec, "replace"))
