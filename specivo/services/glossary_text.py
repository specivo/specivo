"""The text the glossary matcher reads: a source's text, with code and URLs masked, and its folded form.

Pure functions (see ``tests/unit/test_glossary_matcher.py``).

- **Source text** is taken as the search index takes it
  (``chunking_service``): an issue is its subject, a blank line and its
  description; a wiki page is its title, a blank line and its latest text.
  Spans and passages of a rule mention are offsets into this text.
- **Masking** (:func:`mask_code_and_urls`) replaces every character of code
  and URLs with ``MASK`` (NUL), so offsets do not move and a term never
  matches inside them, nor across them. A term inside code is not a mention,
  as a key inside code is not a link (``markdown_service.extract_links``);
  the scan is a linear approximation of that parse: fenced blocks (``` and
  ~~~, closed by the same fence at the start of a line), indented code blocks
  (a block indented four spaces or a tab, unless it continues a list), code
  spans (matching backtick runs within one paragraph), bare URLs (the
  renderer's ``BARE_URL_PATTERN``), ``<scheme:...>`` autolinks, Markdown link
  and image targets (``[text](target)``: the text still counts) and
  reference definitions (``[id]: target``).
- **Folding** (:func:`fold`): NFKC and, unless the term matches case,
  case folding, with a map from each folded character back to the original
  characters it came from, so a match is reported in source offsets.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from specivo.services.markdown_service import BARE_URL_PATTERN

#: What a masked character becomes: not a word character, not white space.
MASK = "\x00"

_FENCE_RE = re.compile(r"^(?P<fence>~{3,}|`{3,})[^\n]*\n.*?(?<=\n)(?P=fence)[ \t]*$", re.MULTILINE | re.DOTALL)
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n")
_LIST_ITEM_RE = re.compile(r"^[ ]{0,3}(?:[*+-]|\d{1,9}[.)])[ \t]")
# A code span: a backtick run, the shortest text up to the same run, inside one paragraph.
_CODE_SPAN_RE = re.compile(r"(?<![\\`])(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=ticks)(?!`)", re.DOTALL)
_BARE_URL_RE = re.compile(BARE_URL_PATTERN)
_AUTOLINK_RE = re.compile(r"<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*>")
_LINK_TARGET_RE = re.compile(r"\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)")
_REFERENCE_RE = re.compile(r"^[ ]{0,3}\[[^\]\n]+\]:[ \t]*\S+(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'))?[ \t]*$", re.MULTILINE)


def issue_text(subject: str | None, description: str | None) -> str:
    """An issue's text as the search index reads it: the subject, then a blank line and the description."""
    text = subject or ""
    if description:
        text += "\n\n" + description
    return text


def page_text(title: str | None, body: str | None) -> str:
    """A wiki page's text as the search index reads it: the title, then a blank line and the latest text."""
    text = title or ""
    if body and body.strip():
        text += "\n\n" + body
    return text


# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------


def _blank(chars: list[str], start: int, end: int) -> None:
    chars[start:end] = MASK * (end - start)


def _blocks(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` of each block of *text*: the runs of lines between blank lines."""
    out: list[tuple[int, int]] = []
    start = 0
    for gap in _BLANK_LINE_RE.finditer(text):
        out.append((start, gap.start()))
        start = gap.end()
    out.append((start, len(text)))
    return out


def _mask_indented(text: str, chars: list[str]) -> None:
    """Mask indented code blocks: a block whose first line starts with four spaces or a tab.

    An indented block right after a list item (or after another such block)
    continues the list, as Python-Markdown reads it, and stays text.
    """
    in_list = False
    for start, end in _blocks(text):
        block = text[start:end]
        if not block.strip(" \t\n" + MASK):
            continue
        if block.startswith(("    ", "\t")):
            if not in_list:
                _blank(chars, start, end)
            continue
        in_list = _LIST_ITEM_RE.match(block) is not None


def _mask_links(masked: str, chars: list[str]) -> None:
    """Mask bare URLs, autolinks, link targets (after their ``]``) and reference targets (after ``]:``)."""
    for m in _BARE_URL_RE.finditer(masked):
        _blank(chars, m.start(1), m.end())
    for m in _AUTOLINK_RE.finditer(masked):
        _blank(chars, m.start(), m.end())
    for m in _LINK_TARGET_RE.finditer(masked):
        _blank(chars, m.start() + 1, m.end())
    for m in _REFERENCE_RE.finditer(masked):
        _blank(chars, masked.index("]:", m.start()) + 2, m.end())


def _mask_pattern(pattern: re.Pattern[str], text: str, chars: list[str]) -> str:
    for m in pattern.finditer(text):
        _blank(chars, m.start(), m.end())
    return "".join(chars)


def mask_code_and_urls(text: str) -> str:
    """*text* with its code and URLs masked (see the module docstring); the same length."""
    if not text:
        return text
    chars = list(text)
    masked = _mask_pattern(_FENCE_RE, text, chars) if "```" in text or "~~~" in text else text
    if "    " in masked or "\t" in masked:
        _mask_indented(masked, chars)
        masked = "".join(chars)
    if "`" in masked:
        masked = _mask_pattern(_CODE_SPAN_RE, masked, chars)
    _mask_links(masked, chars)
    return "".join(chars)


# ---------------------------------------------------------------------------
# Folding
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Folded:
    """Folded text, and for each of its characters the source range ``[starts[i], ends[i])`` it came from."""

    text: str
    starts: list[int]
    ends: list[int]

    def source_span(self, start: int, end: int) -> tuple[int, int]:
        """The source offsets of the folded range ``[start, end)``."""
        return self.starts[start], self.ends[end - 1]


def _fold_piece(piece: str, casefold: bool) -> str:
    folded = unicodedata.normalize("NFKC", piece)
    return folded.casefold() if casefold else folded


def _segments(line: str) -> list[str]:
    """*line* cut before each character that is not a combining mark (a base and its marks stay together)."""
    out: list[str] = []
    for ch in line:
        if out and unicodedata.combining(ch):
            out[-1] += ch
        else:
            out.append(ch)
    return out


def fold(text: str, *, casefold: bool = True) -> Folded:
    """*text* in NFKC (and case-folded with *casefold*), mapped back to its source offsets.

    A line that NFKC leaves alone and whose case folding keeps its length is
    mapped one to one (the fast path, for most text); another line is folded
    a base character and its combining marks at a time.
    """
    if text.isascii():
        out = text.lower() if casefold else text
        return Folded(out, list(range(len(text))), list(range(1, len(text) + 1)))
    parts: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        folded = line.casefold() if casefold else line
        if unicodedata.is_normalized("NFKC", line) and len(folded) == len(line):
            parts.append(folded)
            starts.extend(range(offset, offset + len(line)))
            ends.extend(range(offset + 1, offset + len(line) + 1))
        else:
            position = offset
            for segment in _segments(line):
                out = _fold_piece(segment, casefold)
                parts.append(out)
                starts.extend([position] * len(out))
                ends.extend([position + len(segment)] * len(out))
                position += len(segment)
        offset += len(line)
    return Folded("".join(parts), starts, ends)


def fold_term(term: str, *, casefold: bool = True) -> str:
    """A term as the matcher compares it: NFKC, case-folded unless *casefold* is off, single spaces."""
    return " ".join(_fold_piece(term, casefold).split())
