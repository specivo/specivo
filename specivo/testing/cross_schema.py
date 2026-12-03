"""Which tables of schema ``conv`` and of the core schema one SQL statement names, and whether that is allowed.

The boundary test records the SQL of a run over the conversations services
(``recorded_statements``) and checks each statement with :func:`violation`
against :mod:`specivo.conversations.cross_schema_allowlist`.

How tables are found (:func:`tables_in`), on the SQL text as the driver
received it, so raw SQL counts the same as ORM statements:

- string literals and comments are dropped first (the allow-list tags are
  read from the comments before);
- a name qualified by ``conv`` (``conv.passages``, ``"conv"."passages"``,
  also inside a column reference ``conv.passages.text``) is a ``conv`` table;
- a name in a table position (after ``FROM``, ``JOIN``, ``UPDATE``,
  ``INTO``, ``USING``, ``ONLY``, or after a comma of a ``FROM`` list), bare
  or qualified by ``public``, is a core table when it is one of the known
  core tables; a name followed by ``(`` there is a function, not a table;
- the names a ``WITH`` defines (``name AS (``, ``name AS MATERIALIZED (``,
  ``name (columns) AS (``) are not tables, even when one shadows a core table.

Quoted names keep their case; bare names are lower-cased, as PostgreSQL does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from specivo.conversations.cross_schema_allowlist import ALLOWED, TAG_PREFIX

CONV_SCHEMA = "conv"
CORE_SCHEMA = "public"

_TAG = re.compile(r"/\*\s*" + re.escape(TAG_PREFIX) + r"([A-Za-z0-9_]+)\s*\*/")
# Strings ('' doubles a quote; E'' strings escape with a backslash), dollar-quoted bodies, comments.
_NOISE = re.compile(
    r"""(?:[Ee]'(?:[^'\\]|\\.|'')*')|(?:'(?:[^']|'')*')|(?:\$([A-Za-z_]*)\$.*?\$\1\$)|(?:/\*.*?\*/)|(?:--[^\n]*)""",
    re.DOTALL,
)
_TOKEN = re.compile(r'"(?:[^"]|"")*"|[A-Za-z_][A-Za-z0-9_$]*|[(),.;]|[^\sA-Za-z_(),.;"]+')

_TABLE_KEYWORDS = frozenset({"from", "join", "update", "into", "using", "only"})
# Keywords that end a FROM list at their depth.
_CLAUSE_END = frozenset(
    {
        "where", "group", "order", "having", "limit", "offset", "for", "union", "intersect", "except",
        "on", "returning", "set", "values", "window", "select", "fetch", "conflict", "do",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class _Tok:
    text: str
    ident: str | None  # the identifier's name (case-folded unless quoted); None for punctuation
    quoted: bool


def _tokens(sql: str) -> list[_Tok]:
    out: list[_Tok] = []
    for raw in _TOKEN.findall(sql):
        if raw.startswith('"'):
            out.append(_Tok(raw, raw[1:-1].replace('""', '"'), True))
        elif raw[0].isalpha() or raw[0] == "_":
            out.append(_Tok(raw, raw.lower(), False))
        else:
            out.append(_Tok(raw, None, False))
    return out


def tags_in(sql: str) -> set[str]:
    """The allow-list tags (``/* conv-join:<name> */``) of *sql*."""
    return set(_TAG.findall(sql))


def _keyword(tok: _Tok | None, *words: str) -> bool:
    return tok is not None and not tok.quoted and tok.ident in words


def _cte_names(toks: list[_Tok]) -> set[str]:
    """Names defined by a ``WITH``: ``name AS [NOT] [MATERIALIZED] (`` or ``name (cols) AS (``."""
    names: set[str] = set()
    for i, tok in enumerate(toks):
        if tok.ident is None or tok.quoted is False and tok.ident in ("as", "not", "materialized"):
            continue
        j = i + 1
        if j < len(toks) and toks[j].text == "(":  # a column list
            depth = 0
            while j < len(toks):
                depth += {"(": 1, ")": -1}.get(toks[j].text, 0)
                j += 1
                if depth == 0:
                    break
        if not _keyword(toks[j] if j < len(toks) else None, "as"):
            continue
        j += 1
        while _keyword(toks[j] if j < len(toks) else None, "not", "materialized"):
            j += 1
        if j < len(toks) and toks[j].text == "(":
            names.add(tok.ident)
    return names


def _qualified(toks: list[_Tok], i: int) -> tuple[str | None, str, int]:
    """The (schema, name) starting at token *i*, and the index after it."""
    if i + 2 < len(toks) and toks[i + 1].text == "." and toks[i + 2].ident is not None:
        return toks[i].ident, str(toks[i + 2].ident), i + 3
    return None, str(toks[i].ident), i + 1


def tables_in(sql: str, core_tables: frozenset[str]) -> tuple[set[str], set[str]]:
    """``(conv tables, core tables)`` that *sql* names; see the module docstring."""
    toks = _tokens(_NOISE.sub(" ", sql))
    ctes = _cte_names(toks)
    conv: set[str] = set()
    core: set[str] = set()
    # Any name qualified by the conv schema, wherever it stands.
    for i in range(len(toks) - 2):
        if toks[i].ident == CONV_SCHEMA and toks[i + 1].text == "." and toks[i + 2].ident is not None:
            conv.add(str(toks[i + 2].ident))
    clause: list[str | None] = [None]  # the clause open at each parenthesis depth
    expect_table = False
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok.text == "(":
            clause.append(None)
            expect_table = False
        elif tok.text == ")":
            if len(clause) > 1:
                clause.pop()
            expect_table = False
        elif tok.text == ",":
            expect_table = clause[-1] == "from"
        elif tok.ident is not None and not tok.quoted and tok.ident in _TABLE_KEYWORDS:
            if tok.ident == "from":
                clause[-1] = "from"
            expect_table = True
        elif tok.ident is not None and not tok.quoted and tok.ident in _CLAUSE_END:
            clause[-1] = None
            expect_table = False
        elif tok.ident is not None and expect_table:
            schema, name, after = _qualified(toks, i)
            is_call = after < len(toks) and toks[after].text == "("
            if not is_call:
                if schema in (None, CORE_SCHEMA) and name in core_tables and not (schema is None and name in ctes):
                    core.add(name)
                elif schema == CONV_SCHEMA:
                    conv.add(name)
            expect_table = False
            i = after
            continue
        else:
            expect_table = False
        i += 1
    return conv, core


def violation(sql: str, core_tables: frozenset[str]) -> str | None:
    """Why *sql* breaks the boundary, or None when it names one schema only or is an allowed join."""
    conv, core = tables_in(sql, core_tables)
    if not conv or not core:
        return None
    tags = tags_in(sql)
    if not tags:
        return f"joins conv {sorted(conv)} with core {sorted(core)} and is on no allow-list entry"
    unknown = sorted(tags - set(ALLOWED))
    if unknown:
        return f"carries tags {unknown} that are not on the allow-list"
    allowed_conv = set().union(*(ALLOWED[t].conv_tables for t in tags))
    if conv - allowed_conv:
        return f"names conv {sorted(conv - allowed_conv)}, which its tags {sorted(tags)} do not allow"
    declared = set().union(*(ALLOWED[t].core_tables for t in tags))
    if not core & declared:
        return f"names none of the core tables {sorted(declared)} its tags {sorted(tags)} declare"
    return None
