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

What a tag allows (:func:`violation`): the tag marks the select it stands in
(and the selects inside it). A ``conv`` table in a table position outside
every tagged select fails; inside one, it must be a table its entry lists;
the tagged select itself may join no core table directly (core rows reach it
only through the subquery core built, such as the visible links); the select
around it (the nearest enclosing select) may join only core tables the entry
declares, so its ``conv`` rows are not carried to another core table one
level up; and the statement must name a core table the entry declares.

Quoted names keep their case; bare names are lower-cased, as PostgreSQL does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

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
# Keywords that end a FROM list at their depth (``ON`` does not: ``JOIN x ON ..., y`` lists y too).
_CLAUSE_END = frozenset(
    {
        "where", "group", "order", "having", "limit", "offset", "for", "union", "intersect", "except",
        "returning", "set", "values", "window", "select", "fetch", "conflict", "do",
    }
)  # fmt: skip
# A tag comment becomes this identifier before comments are dropped, so the walk knows where it stood.
_TAG_MARK = "__conv_join__"


@dataclass(frozen=True, slots=True)
class _Tok:
    text: str
    ident: str | None  # the identifier's name (case-folded unless quoted); None for punctuation
    quoted: bool

    def keyword(self, *words: str) -> bool:
        return self.ident is not None and not self.quoted and self.ident in words


def _tokens(sql: str) -> list[_Tok]:
    sql = _TAG.sub(lambda m: f" {_TAG_MARK}{m.group(1).lower()} ", sql)
    out: list[_Tok] = []
    for raw in _TOKEN.findall(_NOISE.sub(" ", sql)):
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


def _after_parens(toks: list[_Tok], j: int) -> int:
    """The index after the parenthesised group starting at *j* (``(``), or *j* when none starts there."""
    if j >= len(toks) or toks[j].text != "(":
        return j
    depth = 0
    while j < len(toks):
        depth += {"(": 1, ")": -1}.get(toks[j].text, 0)
        j += 1
        if depth == 0:
            break
    return j


def _cte_names(toks: list[_Tok]) -> set[str]:
    """Names defined by a ``WITH``: ``name AS [NOT] [MATERIALIZED] (`` or ``name (cols) AS (``."""
    names: set[str] = set()
    for i, tok in enumerate(toks):
        if tok.ident is None or tok.keyword("as", "not", "materialized"):
            continue
        j = _after_parens(toks, i + 1)
        if j >= len(toks) or not toks[j].keyword("as"):
            continue
        j += 1
        while j < len(toks) and toks[j].keyword("not", "materialized"):
            j += 1
        if j < len(toks) and toks[j].text == "(":
            names.add(tok.ident)
    return names


def _qualified(toks: list[_Tok], i: int) -> tuple[str | None, str, int]:
    """The (schema, name) starting at token *i*, and the index after it."""
    if i + 2 < len(toks) and toks[i + 1].text == "." and toks[i + 2].ident is not None:
        return toks[i].ident, str(toks[i + 2].ident), i + 3
    return None, str(toks[i].ident), i + 1


@dataclass(slots=True)
class _Frame:
    """One parenthesis level: the clause open there, its tag (or its nearest tagged ancestor's)."""

    tag: str | None
    own_tag: bool = False
    clause: str | None = None
    parent: _Frame | None = None
    #: Whether a ``SELECT`` (or another statement with a ``FROM``) stands at this level.
    selects: bool = False
    #: The core tables in this level's table positions.
    core: set[str] = field(default_factory=set)


@dataclass(slots=True)
class Analysis:
    """What one statement names, and where."""

    conv: set[str]
    core: set[str]
    tags: set[str]
    #: ``conv`` tables in a table position outside every tagged select.
    untagged_conv: set[str]
    #: By tag: the ``conv`` tables in its select (and below it).
    tagged_conv: dict[str, set[str]]
    #: By tag: the core tables its own select joins directly (core reaches it only through subqueries).
    tagged_core: dict[str, set[str]]
    #: By tag: the core tables the select around it joins (filled at the end of the walk).
    around_core: dict[str, set[str]] = field(default_factory=dict)


class _Walk:
    def __init__(self, toks: list[_Tok], core_tables: frozenset[str]) -> None:
        self.toks, self.core_tables, self.ctes = toks, core_tables, _cte_names(toks)
        self.frames = [_Frame(tag=None)]
        self.result = Analysis(set(), set(), set(), set(), {}, {})
        self.expect_table = False
        self.around: list[tuple[str, _Frame]] = []

    def run(self) -> Analysis:
        toks = self.toks
        for i in range(len(toks) - 2):
            if toks[i].ident == CONV_SCHEMA and toks[i + 1].text == "." and toks[i + 2].ident is not None:
                self.result.conv.add(str(toks[i + 2].ident))
        i = 0
        while i < len(toks):
            i = self._step(i)
        for tag, frame in self.around:
            self.result.around_core.setdefault(tag, set()).update(frame.core)
        return self.result

    def _step(self, i: int) -> int:
        tok, frame = self.toks[i], self.frames[-1]
        if tok.text in "()":
            self._paren(tok.text, frame)
        elif tok.ident is not None and tok.ident.startswith(_TAG_MARK):
            frame.tag, frame.own_tag = tok.ident[len(_TAG_MARK) :], True
            self.result.tags.add(frame.tag)
        elif tok.text == ",":
            self.expect_table = frame.clause == "from"
            return i + 1
        elif tok.keyword(*_TABLE_KEYWORDS, *_CLAUSE_END):
            self.expect_table = _clause(tok, frame)
            return i + 1
        elif tok.ident is not None and self.expect_table:
            self.expect_table = False
            return self._table(i, frame)
        self.expect_table = False
        return i + 1

    def _paren(self, text: str, frame: _Frame) -> None:
        if text == "(":
            self.frames.append(_Frame(tag=frame.tag, parent=frame))
        elif len(self.frames) > 1:
            closed = self.frames.pop()
            if closed.own_tag and closed.tag is not None:
                self.around.append((closed.tag, _enclosing_select(closed)))

    def _table(self, i: int, frame: _Frame) -> int:
        schema, name, after = _qualified(self.toks, i)
        if after < len(self.toks) and self.toks[after].text == "(":
            return after  # a function in FROM
        if schema == CONV_SCHEMA:
            self._conv(name, frame)
        elif schema in (None, CORE_SCHEMA) and name in self.core_tables and not (schema is None and name in self.ctes):
            self._core(name, frame)
        return after

    def _conv(self, name: str, frame: _Frame) -> None:
        self.result.conv.add(name)
        if frame.tag is None:
            self.result.untagged_conv.add(name)
        else:
            self.result.tagged_conv.setdefault(frame.tag, set()).add(name)

    def _core(self, name: str, frame: _Frame) -> None:
        self.result.core.add(name)
        frame.core.add(name)
        if frame.own_tag and frame.tag is not None:
            self.result.tagged_core.setdefault(frame.tag, set()).add(name)


def _clause(tok: _Tok, frame: _Frame) -> bool:
    """Note the clause *tok* opens or ends at *frame*'s level; whether a table name follows."""
    if tok.ident in _TABLE_KEYWORDS:
        frame.clause = "from" if tok.ident == "from" else frame.clause
        frame.selects = True
        return True
    frame.clause = None
    frame.selects = frame.selects or tok.ident == "select"
    return False


def _enclosing_select(frame: _Frame) -> _Frame:
    """The nearest level above *frame* with a select of its own (grouping parentheses have none)."""
    above = frame.parent
    while above is not None and not above.selects and above.parent is not None:
        above = above.parent
    return above if above is not None else frame


def analyse(sql: str, core_tables: frozenset[str]) -> Analysis:
    """Where *sql* names ``conv`` and core tables; see the module docstring."""
    return _Walk(_tokens(sql), core_tables).run()


def tables_in(sql: str, core_tables: frozenset[str]) -> tuple[set[str], set[str]]:
    """``(conv tables, core tables)`` that *sql* names; see the module docstring."""
    found = analyse(sql, core_tables)
    return found.conv, found.core


def violation(sql: str, core_tables: frozenset[str]) -> str | None:
    """Why *sql* breaks the boundary, or None when it names one schema only or is an allowed join."""
    found = analyse(sql, core_tables)
    if not found.conv or not found.core:
        return None
    if found.untagged_conv or not found.tags:
        conv = sorted(found.untagged_conv or found.conv)
        return f"joins conv {conv} with core {sorted(found.core)} and is on no allow-list entry"
    unknown = sorted(found.tags - set(ALLOWED))
    if unknown:
        return f"carries tags {unknown} that are not on the allow-list"
    problems = (_tag_problem(found, tag) for tag in sorted(found.tags))
    return next((p for p in problems if p is not None), None)


def _tag_problem(found: Analysis, tag: str) -> str | None:
    """What the select tagged *tag* does that its entry does not allow."""
    entry = ALLOWED[tag]
    extra = found.tagged_conv.get(tag, set()) - entry.conv_tables
    if extra:
        return f"names conv {sorted(extra)} in the select tagged {tag!r}, which does not allow it"
    if found.tagged_core.get(tag):
        return f"joins core {sorted(found.tagged_core[tag])} directly in the select tagged {tag!r}"
    around = found.around_core.get(tag, set()) - entry.core_tables
    if around:
        return f"joins core {sorted(around)} with the select tagged {tag!r}, which does not declare it"
    if not found.core & entry.core_tables:
        return f"names none of the core tables {sorted(entry.core_tables)} that {tag!r} declares"
    return None
