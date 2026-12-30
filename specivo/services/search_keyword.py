"""Keyword-search SQL: constant tsqueries per search language, capped candidates and capped counts.

**One constant tsquery per language.** Every project has a full-text language
(``specivo_fts_config(project_id)``) that its rows are indexed with, and a
query must be parsed with the same one. Building the tsquery per row
(``plainto_tsquery(specivo_fts_config(i.project_id), …)``) made it depend on
the row, so the planner could not use the GIN indexes and scanned every
issue, wiki version and chunk on each search. Instead the languages of the
projects in scope are resolved first (:func:`language_branches`): nearly
always one, and then the query is one constant tsquery with no extra project
filter. Projects in other languages each get their own ``UNION ALL`` branch,
limited to their project ids. The language is bound as its ``regconfig`` OID
(an integer), never as text interpolated into SQL. A query that is only
issue references (``ACME-42``) needs no language at all and runs as one branch.

**Capped candidates.** A common word can match a fifth of all rows, and
ranking all of them with ``ts_rank_cd`` (which reads each row's vector) cost
seconds. Each branch keeps the newest :data:`RANK_CANDIDATES` matches by id
(``ORDER BY id DESC LIMIT``, which the planner serves either from the GIN
bitmap for a rare word or by walking the primary key backwards for a common
one), and only those are ranked. The trade-off: when a word matches more than
that many rows of a type, an older row can rank below newer ones it would
have beaten, or not be listed at all. Search serves no page past
:data:`~specivo.core.constants.MAX_SEARCH_OFFSET` anyway, so the cap is the
deepest page plus one, and recency is what people searching a common word
usually want.

**Capped counts.** The candidates of every type are one materialized CTE, so
the per-type counts shown on the filter tabs come from the same scan as the
results, in the same statement, and stop at the candidate cap. Counts above
:data:`~specivo.core.constants.SEARCH_COUNT_CAP` are reported as ``1000+``
(:func:`cap_counts`).

Snippets (``ts_headline``, which parses the whole text) are made only for the
rows of the page returned, in the outermost ``SELECT``.

**Readable projects first.** For a non-administrator the search first lists
the projects they may read anything in (``user_visibility``) and limits every
branch to them (``project_id = ANY(...)``, on the indexed project columns).
Without it, a common word walked the newest matches of the whole instance
testing visibility row by row, nearly all of it in projects the reader
cannot see. The same list scopes the language lookup, which so never reads
another project. The statement runs under a time limit
(:data:`~specivo.core.constants.SEARCH_STATEMENT_TIMEOUT_MS`, :func:`run_bounded`).

Visibility is unchanged: every branch carries the same visibility, module
gate, project and filter clauses the search built before, applied before the
``LIMIT``; the readable-project list only narrows the rows they test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError

from specivo.core.constants import (
    MAX_PAGE_LIMIT,
    MAX_SEARCH_OFFSET,
    SEARCH_COUNT_CAP,
    SEARCH_FTS_HEADLINE_OPTIONS,
    SEARCH_SNIPPET_MAX_CHARS,
    SEARCH_STATEMENT_TIMEOUT_MS,
)
from specivo.core.exceptions import AppError
from specivo.core.statement_timeout import is_statement_timeout
from specivo.schemas.search import SearchResultType, SearchSourceType
from specivo.services import search_attachment_gate as attachment_sql
from specivo.services import search_decisions

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: Most rows one keyword-search part returns: the deepest offset plus one page.
MAX_PART_ROWS = MAX_SEARCH_OFFSET + MAX_PAGE_LIMIT
#: Matches ranked per type and language branch (see the module docstring for the trade-off).
#: At least the deepest page search serves, and more than the count cap, so a count past
#: the cap shows as such.
RANK_CANDIDATES = max(MAX_PART_ROWS, SEARCH_COUNT_CAP + 1)

#: Keyword-search result types, in the order their parts are joined.
FTS_TYPES: tuple[str, ...] = ("issues", "wiki", "comments", "attachments", "decisions")
#: Types that cannot carry tags: left out while a tag filter is on.
UNTAGGABLE_TYPES = frozenset({"comments", "attachments", "decisions"})

_SRT_ISSUE = SearchResultType.ISSUE.value
_SRT_WIKI = SearchResultType.WIKI.value
_SRT_COMMENT = SearchResultType.COMMENT.value
_SRT_ATTACHMENT = SearchResultType.ATTACHMENT.value
_SST_JOURNAL = SearchSourceType.JOURNAL.value
_SST_ATTACHMENT = SearchSourceType.ATTACHMENT.value


class _Parsed(Protocol):
    """What the SQL needs of a parsed query (``search_service._ParsedQuery``)."""

    @property
    def identifiers(self) -> list[str]: ...

    @property
    def has_text(self) -> bool: ...


# ---------------------------------------------------------------------------
# Language branches
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LanguageBranch:
    """The projects in scope that share one full-text language.

    ``cfg_oid`` is the language's ``regconfig`` OID; None for a query of
    issue references only, which matches the same lexemes in every language.
    ``project_ids`` is None when the branch covers the whole scope, so it adds
    no filter of its own.
    """

    index: int
    cfg_oid: int | None
    project_ids: list[int] | None = None

    def bind(self, params: dict[str, Any]) -> None:
        if self.cfg_oid is not None:
            params[f"fts_cfg_{self.index}"] = self.cfg_oid
        if self.project_ids is not None:
            params[f"fts_projects_{self.index}"] = self.project_ids

    def cfg_sql(self, project_column: str) -> str:
        """The branch's regconfig: a constant, or the row project's language for a reference-only query."""
        if self.cfg_oid is None:
            return f"specivo_fts_config({project_column})"
        return f"CAST(CAST(:fts_cfg_{self.index} AS oid) AS regconfig)"

    def tsquery_sql(self, parsed: _Parsed) -> str:
        """The branch's tsquery, constant for the statement so the GIN index can serve it.

        Free text goes through ``plainto_tsquery`` after ``specivo_fts_text``
        (bound as ``:query``); issue references are ANDed in as exact lexemes
        (``:identifier_query``). Each operand appears only when present, since
        an empty tsquery operand makes PostgreSQL log a notice.
        """
        identifier_query = "CAST(:identifier_query AS tsquery)"
        if self.cfg_oid is None:
            return identifier_query
        text_query = f"plainto_tsquery({self.cfg_sql('')}, specivo_fts_text(:query))"
        if not parsed.identifiers:
            return text_query
        return f"({text_query} && {identifier_query})"

    def project_filter(self, column: str) -> str:
        if self.project_ids is None:
            return ""
        return f"AND {column} = ANY(:fts_projects_{self.index})"


#: A project's full-text language as a ``regconfig`` OID, in plain SQL (alias ``p``): what
#: ``specivo_fts_config(p.id)``, which the index triggers call, returns. The project's own
#: language when it names a configuration, else (when blank) the instance default
#: (``search_fts_language``), else ``english``; an unknown name falls back to ``english``.
#: Plain SQL lets the planner run it as a join, where the plpgsql function would be
#: called once per project.
PROJECT_FTS_CONFIG_SQL = """CAST(COALESCE(
        (SELECT CAST(l.lang AS regconfig)
         FROM (SELECT CASE WHEN COALESCE(p.fts_language, '') <> '' THEN CAST(p.fts_language AS text)
                           ELSE (SELECT s.value FROM settings s WHERE s.key = 'search_fts_language')
                      END AS lang) l
         WHERE EXISTS (SELECT 1 FROM pg_ts_config c WHERE c.cfgname = l.lang)),
        CAST('english' AS regconfig)) AS oid)"""


async def language_branches(session: AsyncSession, parsed: _Parsed, scope: list[int] | None) -> list[LanguageBranch]:
    """The language branches of a search over the projects *scope* (every project when None).

    Empty when the scope holds no project. A non-administrator's scope is
    already narrowed to the projects they may read, so the languages of
    other projects are neither looked up nor revealed by the branches.
    """
    if scope is not None and not scope:
        return []
    if not parsed.has_text:
        return [LanguageBranch(index=0, cfg_oid=None)]
    where = "" if scope is None else "WHERE p.id = ANY(:scope)"
    rows = (
        await session.execute(
            text(
                f"SELECT {PROJECT_FTS_CONFIG_SQL} AS cfg, array_agg(p.id ORDER BY p.id) AS ids "  # noqa: S608
                f"FROM projects p {where} GROUP BY 1 ORDER BY 1"
            ),
            {} if scope is None else {"scope": scope},
        )
    ).all()
    if len(rows) == 1:
        return [LanguageBranch(index=0, cfg_oid=int(rows[0].cfg))]
    return [LanguageBranch(index=i, cfg_oid=int(row.cfg), project_ids=list(row.ids)) for i, row in enumerate(rows)]


class SearchTimeoutError(AppError):
    """The keyword statement ran past :data:`~specivo.core.constants.SEARCH_STATEMENT_TIMEOUT_MS`."""

    def __init__(self) -> None:
        super().__init__(
            code="search_timeout",
            message="The search took too long. Narrow it: add words, or search one project or one kind of result.",
            status_code=503,
        )


#: Sets, for the savepoint the keyword statement runs in, its time limit (the lower of
#: the search's and one already in force, e.g. an anonymous reader's) and custom plans:
#: prepared statements switch to a generic plan after a few runs, and a generic plan
#: cannot see how common a search word is, so it would pick one access path (GIN bitmap,
#: or walking the primary key) for rare and common words alike.
_BOUND_STATEMENT = text(
    "SELECT set_config('statement_timeout',"
    " CAST(CASE WHEN CAST(s.setting AS integer) BETWEEN 1 AND :limit_ms"
    " THEN CAST(s.setting AS integer) ELSE :limit_ms END AS text), true),"
    " set_config('plan_cache_mode', 'force_custom_plan', true)"
    " FROM pg_settings s WHERE s.name = 'statement_timeout'"
)


@asynccontextmanager
async def bounded(session: AsyncSession) -> AsyncIterator[None]:
    """Run the block's reads with the time limit and custom plans of a keyword search.

    In a savepoint, always rolled back afterwards, so no setting made in it
    outlives it. Past the limit it raises :class:`SearchTimeoutError`, which the
    API answers with a 503 rather than an internal error; any signed-in caller
    can send a query, so none runs unbounded.
    """
    savepoint = await session.begin_nested()
    try:
        await session.execute(_BOUND_STATEMENT, {"limit_ms": SEARCH_STATEMENT_TIMEOUT_MS})
        yield
    except DBAPIError as exc:
        if not is_statement_timeout(exc):
            raise
        raise SearchTimeoutError from None
    finally:
        if savepoint.is_active:
            await savepoint.rollback()


async def run_bounded(session: AsyncSession, sql: str, params: dict[str, Any]) -> Sequence[Row[Any]]:
    """Run the keyword statement *sql* with a time limit and custom plans (:func:`bounded`); its rows."""
    async with bounded(session):
        return (await session.execute(text(sql), params)).all()


# ---------------------------------------------------------------------------
# Statement
# ---------------------------------------------------------------------------


@dataclass
class FtsQuery:
    """The SQL fragments the keyword-search parts of one query share."""

    user: User
    parsed: _Parsed
    #: Whether the search is limited to ``:project_ids``: a project scope, an API key's
    #: project limit, or the projects a non-administrator may read.
    scoped: bool
    issue_visibility: str
    wiki_visibility: str
    comment_visibility: str
    attachment_visibility: str
    issue_filter_sql: str
    pinned_exclusion: str = ""
    wiki_tag_filter: str = ""
    tags_active: bool = False
    walk_projects: bool = False

    def project_filter(self, column: str) -> str:
        return f"AND {column} = ANY(:project_ids)" if self.scoped else ""


def _newest(q: FtsQuery, sql: str, project: str, row_id: str) -> str:
    """Keep the newest matching rows, walking a scoped index per project when available.

    Each walk applies the full visibility predicate and keeps the global
    limit. Merging those bounded lists gives exactly the same top rows as
    ordering the whole scope. Unscoped search retains the GIN/PK plan.
    """
    top = f"ORDER BY {row_id} DESC LIMIT :rank_candidates"
    if not q.walk_projects:
        return f"{sql} {top}"
    return f"""
        SELECT candidate.*
        FROM unnest(CAST(:project_ids AS integer[])) AS scope_project(id)
        CROSS JOIN LATERAL (
            {sql}
            AND {project} = scope_project.id
            {top}
        ) candidate
        ORDER BY candidate.doc_id DESC LIMIT :rank_candidates
    """  # noqa: S608


#: A type's candidate rows for one branch: ``id`` (the result), ``doc_id`` (the row its text is in),
#: ``pid`` (its project), ``sv`` (its vector) and ``query``, newest first, at most ``:rank_candidates``.
_Candidates = Callable[[FtsQuery, LanguageBranch, str], str]


def _issue_candidates(q: FtsQuery, branch: LanguageBranch, tsq: str) -> str:
    sql = f"""
        SELECT i.id, i.id AS doc_id, i.project_id AS pid, i.search_vector AS sv, {tsq} AS query
        FROM issues i
        WHERE i.search_vector @@ {tsq}
        {branch.project_filter("i.project_id")}
        {q.project_filter("i.project_id")}
        {q.issue_visibility}
        {q.issue_filter_sql}
        {q.pinned_exclusion}
    """  # noqa: S608
    return _newest(q, sql, "i.project_id", "i.id")


def _wiki_candidates(q: FtsQuery, branch: LanguageBranch, tsq: str) -> str:
    # Only the current version of a page is searched (partial index ix_wiki_contents_search_gin_current).
    return f"""
        SELECT wp.id, wc.id AS doc_id, w.project_id AS pid, wc.search_vector AS sv, {tsq} AS query
        FROM wiki_contents wc
        JOIN wiki_pages wp ON wp.id = wc.page_id
        JOIN wikis w ON w.id = wp.wiki_id
        WHERE wc.is_current AND wc.search_vector @@ {tsq}
        AND wp.deleted_at IS NULL
        {branch.project_filter("w.project_id")}
        {q.project_filter("w.project_id")}
        {q.wiki_visibility}
        {q.wiki_tag_filter}
        ORDER BY wc.id DESC LIMIT :rank_candidates
    """  # noqa: S608


def _comment_candidates(q: FtsQuery, branch: LanguageBranch, tsq: str) -> str:
    """Comments: chunks of source type ``journal``, visible as their issue is (and private notes to admins).

    The search's project scope (and an API key's project limit, folded into
    it) is judged on the issue the comment is on now (``ci.project_id``). The
    chunk's own copy of the project only narrows the rows early, for the
    indexes, and picks the language branch: a copy that lagged behind a move
    could hide a comment from a search, never show one outside its scope.
    """
    sql = f"""
        SELECT j.id, sc.id AS doc_id, sc.project_id AS pid, sc.search_vector AS sv, {tsq} AS query
        FROM search_chunks sc
        JOIN search_sources ss ON ss.id = sc.source_id AND ss.source_type = '{_SST_JOURNAL}'
        JOIN journals j ON j.id = ss.entity_id
        JOIN issues ci ON ci.id = j.issue_id
        WHERE sc.source_type = '{_SST_JOURNAL}' AND sc.search_vector @@ {tsq}
        {branch.project_filter("sc.project_id")}
        {q.project_filter("sc.project_id")}
        {q.project_filter("ci.project_id")}
        {q.comment_visibility}
    """  # noqa: S608
    return _newest(q, sql, "sc.project_id", "sc.id")


def _attachment_candidates(q: FtsQuery, branch: LanguageBranch, tsq: str) -> str:
    """Attachments: chunks of source type ``attachment``, judged by their container.

    The search's project filter reads the container's project, as it always
    has; the chunk's copy only narrows the rows early, for the indexes, and
    picks the language branch (as for comments).
    """
    sql = f"""
        SELECT att.id, sc.id AS doc_id, sc.project_id AS pid, sc.search_vector AS sv, {tsq} AS query
        FROM search_chunks sc
        JOIN search_sources ss ON ss.id = sc.source_id AND ss.source_type = '{_SST_ATTACHMENT}'
        JOIN attachments att ON att.id = ss.entity_id
        {attachment_sql.CONTAINER_JOINS}
        WHERE sc.source_type = '{_SST_ATTACHMENT}' AND sc.search_vector @@ {tsq}
        {branch.project_filter("sc.project_id")}
        {q.project_filter("sc.project_id")}
        {q.project_filter(attachment_sql.PROJECT_ID)}
        {q.attachment_visibility}
    """  # noqa: S608
    return _newest(q, sql, "sc.project_id", "sc.id")


def _decision_candidates(q: FtsQuery, branch: LanguageBranch, tsq: str) -> str:
    project_filter = "\n".join(
        (branch.project_filter("sc.project_id"), q.project_filter("sc.project_id"), q.project_filter("d.project_id"))
    )
    sql = search_decisions.fts_candidates(q.user, tsq, project_filter)
    return _newest(q, sql, "sc.project_id", "sc.id")


#: The best ``:part_limit`` hits of a type as result rows: ``result_type, id, title, subtitle, doc, doc_id,
#: cfg, query, score, project_key``, where ``doc`` is the text the snippet is cut from (``doc_id`` its row,
#: which breaks ties so pages never overlap).
_PAGES: dict[str, str] = {
    "issues": f"""
        SELECT '{_SRT_ISSUE}' AS result_type, i.id, i.project_key || '-' || i.sequence_number AS title,
               i.subject AS subtitle, i.description AS doc, h.doc_id, h.cfg, h.query, h.score, i.project_key
        FROM (SELECT * FROM issues_hits ORDER BY score DESC, id DESC, doc_id DESC LIMIT :part_limit) h
        JOIN issues i ON i.id = h.id
    """,  # noqa: S608
    "wiki": f"""
        SELECT '{_SRT_WIKI}' AS result_type, wp.id, wp.title, wp.slug AS subtitle,
               wc.text AS doc, h.doc_id, h.cfg, h.query, h.score, p.key AS project_key
        FROM (SELECT * FROM wiki_hits ORDER BY score DESC, id DESC, doc_id DESC LIMIT :part_limit) h
        JOIN wiki_contents wc ON wc.id = h.doc_id
        JOIN wiki_pages wp ON wp.id = h.id
        JOIN wikis w ON w.id = wp.wiki_id
        JOIN projects p ON p.id = w.project_id
    """,  # noqa: S608
    "comments": f"""
        SELECT '{_SRT_COMMENT}' AS result_type, j.id, ci.project_key || '-' || ci.sequence_number AS title,
               left(sc.content, {SEARCH_SNIPPET_MAX_CHARS}) AS subtitle,
               sc.content AS doc, h.doc_id, h.cfg, h.query, h.score, ci.project_key
        FROM (SELECT * FROM comments_hits ORDER BY score DESC, id DESC, doc_id DESC LIMIT :part_limit) h
        JOIN search_chunks sc ON sc.id = h.doc_id
        JOIN journals j ON j.id = h.id
        JOIN issues ci ON ci.id = j.issue_id
    """,  # noqa: S608
    "attachments": f"""
        SELECT '{_SRT_ATTACHMENT}' AS result_type, att.id,
               {attachment_sql.TITLE} AS title,
               att.filename AS subtitle, sc.content AS doc, h.doc_id, h.cfg, h.query, h.score,
               ap.key AS project_key
        FROM (SELECT * FROM attachments_hits ORDER BY score DESC, id DESC, doc_id DESC LIMIT :part_limit) h
        JOIN search_chunks sc ON sc.id = h.doc_id
        JOIN attachments att ON att.id = h.id
        {attachment_sql.CONTAINER_JOINS}
        JOIN projects ap ON ap.id = {attachment_sql.PROJECT_ID}
    """,  # noqa: S608
    "decisions": search_decisions.fts_page("decisions_hits"),
}

_CANDIDATES: dict[str, _Candidates] = {
    "issues": _issue_candidates,
    "wiki": _wiki_candidates,
    "comments": _comment_candidates,
    "attachments": _attachment_candidates,
    "decisions": _decision_candidates,
}


def _hits_cte(q: FtsQuery, type_name: str, branches: list[LanguageBranch]) -> str:
    """``<type>_hits``: the ranked candidates of every branch, each scored only after its ``LIMIT``."""
    parts = [
        f"""SELECT c.id, c.doc_id, ts_rank_cd(c.sv, c.query) AS score, c.query, {branch.cfg_sql("c.pid")} AS cfg
            FROM ({_CANDIDATES[type_name](q, branch, branch.tsquery_sql(q.parsed))}) c"""  # noqa: S608
        for branch in branches
    ]
    return f"{type_name}_hits AS MATERIALIZED ({' UNION ALL '.join(parts)})"


def _active(q: FtsQuery, type_name: str) -> bool:
    """Whether *type_name* can match at all: untaggable types cannot while a tag filter is on."""
    return not (type_name in UNTAGGABLE_TYPES and q.tags_active)


def _with_clause(q: FtsQuery, cte_prefix: str, branches: list[LanguageBranch], types: list[str]) -> str:
    """The visibility CTEs (*cte_prefix*, none for admins) and the hits CTE of each of *types* that can match."""
    hits = ",\n".join(_hits_cte(q, t, branches) for t in FTS_TYPES if t in types and _active(q, t))
    return f"{cte_prefix},\n{hits}" if cte_prefix else f"WITH {hits}"


def _counts_sql(q: FtsQuery, count_types: list[str]) -> str:
    """The ``<type>_count`` columns: each type's hits, zero for a type that cannot match."""
    # Type names are the constants of FTS_TYPES, never user input.
    columns = [
        f"(SELECT count(*) FROM {t}_hits) AS {t}_count" if _active(q, t) else f"0 AS {t}_count"  # noqa: S608
        for t in count_types
    ]
    return ", ".join(columns) or "0 AS no_count"


def statement(
    q: FtsQuery,
    scope: str,
    branches: list[LanguageBranch],
    cte_prefix: str,
    *,
    with_counts: bool,
) -> str | None:
    """The keyword search as one statement, or None when *scope* leaves no type to search.

    Each row carries the per-type counts (``<type>_count``, capped by
    :data:`RANK_CANDIDATES`); the result columns follow, NULL in the one row
    returned when nothing on the page matched. Needs the parameters of the
    visibility CTE, of the branches, ``query`` / ``identifier_query``,
    ``limit``, ``offset``, ``part_limit`` and ``rank_candidates``.
    """
    part_types = [t for t in FTS_TYPES if scope in ("all", t) and _active(q, t)]
    if not part_types:
        return None
    # The tabs show every type's count, whatever the scope.
    count_types = list(FTS_TYPES) if with_counts else []
    with_clause = _with_clause(q, cte_prefix, branches, [*part_types, *count_types])
    counts = _counts_sql(q, count_types)
    union_sql = " UNION ALL ".join(f"SELECT * FROM ({_PAGES[t]}) {t}_part" for t in part_types)  # noqa: S608
    return f"""
        {with_clause}
        SELECT n.*, page.result_type, page.id, page.title, page.subtitle,
               ts_headline(page.cfg, specivo_fts_text(page.doc), page.query,
                           '{SEARCH_FTS_HEADLINE_OPTIONS}') AS snippet,
               page.score, page.project_key
        FROM (SELECT {counts}) n
        LEFT JOIN LATERAL (
            SELECT * FROM ({union_sql}) combined
            ORDER BY score DESC, result_type, id DESC, doc_id DESC
            LIMIT :limit OFFSET :offset
        ) page ON true
        ORDER BY page.score DESC, page.result_type, page.id DESC, page.doc_id DESC
    """  # noqa: S608


def cap_count(count: int) -> int:
    """*count* held at one past :data:`SEARCH_COUNT_CAP`: any larger number reads as ``1000+``."""
    return min(count, SEARCH_COUNT_CAP + 1)


def cap_counts(row: Any, pinned: int) -> dict[str, int]:
    """The per-type counts of a statement row, the *pinned* issues added to ``issues``, with ``all``; each capped."""
    counts = {t: int(row._mapping[f"{t}_count"]) for t in FTS_TYPES}
    counts["issues"] += pinned
    capped = {t: cap_count(n) for t, n in counts.items()}
    capped["all"] = cap_count(sum(counts.values()))
    return capped


__all__ = [
    "FTS_TYPES",
    "MAX_PART_ROWS",
    "RANK_CANDIDATES",
    "UNTAGGABLE_TYPES",
    "FtsQuery",
    "LanguageBranch",
    "cap_count",
    "cap_counts",
    "PROJECT_FTS_CONFIG_SQL",
    "SearchTimeoutError",
    "language_branches",
    "run_bounded",
    "statement",
]
