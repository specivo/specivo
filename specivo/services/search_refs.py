"""References a search query names an issue by: ``KEY-42``, an imported ticket number, a forge issue.

:func:`extract_identifiers`, :func:`extract_source_numbers` and
:func:`extract_forge_refs` pull them out of the query;
``search_service.SearchService`` pins the issues they name ahead of the
ranked results.
"""

from __future__ import annotations

import re

from specivo.core.constants import MAX_QUERY_CHARS

# ---------------------------------------------------------------------------
# Identifier tokens (KEY-42)
# ---------------------------------------------------------------------------
#
# PostgreSQL's text-search parser reads ``ACME-42`` as the word ``acme`` and
# the signed integer ``-42``, in every regconfig. So the index triggers also
# store each identifier-shaped token as one lowercase lexeme (``'acme-42'``,
# via ``specivo_fts_identifiers()`` from migration 0034), and the query side
# pulls identifier tokens out of the query and matches them against that
# lexeme. The pattern must stay identical to the one in that migration.

IDENTIFIER_PATTERN = r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]{0,63})-([0-9]{1,18})(?![A-Za-z0-9_])"
IDENTIFIER_RE = re.compile(IDENTIFIER_PATTERN)

# A number from the system an issue was imported from, as a reader writes it:
# ``RT #123`` or ``#123``. A hash glued to other text (``repo#123``, ``&#123;``)
# is something else, and a bare ``123`` would pin noise on every number search.
_SOURCE_NUMBER_RE = re.compile(r"(?<![\w&#-])(?:([^\W\d_][\w-]{0,63})\s+)?(?<![\w&#])#([0-9]{1,18})(?!\w)")

# A forge issue as the forge writes it: ``owner/repo#8`` (also ``group/sub/repo#8``).
# It names a mirrored issue by its source reference (``issue_source_refs``).
_FORGE_REF_RE = re.compile(r"(?<![\w./-])([A-Za-z0-9][\w.-]{0,99}(?:/[\w.-]{1,100}){1,5})#([0-9]{1,18})(?!\w)")

# Bounds the per-query lookup; further tokens are searched as plain text.
MAX_QUERY_IDENTIFIERS = 10

PG_INT_MAX = 2**31 - 1


def extract_identifiers(query: str) -> list[str]:
    """Return the distinct identifier tokens in *query*, uppercased, in order of appearance."""
    seen: list[str] = []
    for match in IDENTIFIER_RE.finditer(query):
        ident = f"{match.group(1)}-{match.group(2)}".upper()
        if ident not in seen:
            seen.append(ident)
            if len(seen) == MAX_QUERY_IDENTIFIERS:
                break
    return seen


def extract_source_numbers(query: str) -> list[tuple[str | None, str]]:
    """Return the distinct ``(word, number)`` pairs in *query*, the word lower-cased or None.

    They are only looked up: free text keeps these tokens, so full-text results
    still follow the issues they pin.
    """
    seen: list[tuple[str | None, str]] = []
    for match in _SOURCE_NUMBER_RE.finditer(query[:MAX_QUERY_CHARS]):
        word = match.group(1)
        # ``ACME-42 #7`` is two references; ACME-42 names no system.
        pair = (None if word is None or IDENTIFIER_RE.fullmatch(word) else word.lower(), match.group(2))
        if pair not in seen:
            seen.append(pair)
            if len(seen) == MAX_QUERY_IDENTIFIERS:
                break
    return seen


def extract_forge_refs(query: str) -> list[str]:
    """Return the distinct ``owner/repo#n`` references in *query*, lower-cased, in order of appearance."""
    seen: list[str] = []
    for match in _FORGE_REF_RE.finditer(query[:MAX_QUERY_CHARS]):
        ref = f"{match.group(1)}#{match.group(2)}".lower()
        if ref not in seen:
            seen.append(ref)
            if len(seen) == MAX_QUERY_IDENTIFIERS:
                break
    return seen
