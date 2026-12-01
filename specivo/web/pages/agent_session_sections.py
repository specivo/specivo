"""The paged, filterable sections of an agent session page: their URL state, issue filter and pager links.

Each section of ``/projects/{key}/agent-sessions/{id}/`` keeps its state in the
page's query string under its own prefix (``issues_``, ``subagents_``,
``usage_``, ``act_``), so links and the back button work, and loads its pages
in place through its own partial route, which takes the same parameter names.
A partial answers htmx with ``HX-Push-Url``: the page URL the browser was on
(``HX-Current-URL``), with the section's parameters replaced by the new ones.

The issue filter of every section suggests and matches only the issues of the
session the reader may see (the rows of its Issues section): a key that is not
one of them, such as a hidden issue's, matches nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import Request, Response

from specivo.core.app_url import prefixed
from specivo.web.pagination import Paging, clamp_to_last, paging_from_text

#: Page sizes of a session page's sections (tool calls, AI usage, issues, subagents); the first is the default.
SECTION_PAGE_SIZES = (20, 50, 100)
#: A section shows its pager only with more items than this.
SECTION_PAGER_MIN = 20
#: Longest issue key the filter takes.
_KEY_MAX = 50
#: Suggestions per request at most.
SUGGESTIONS_MAX = 50

#: The query parameters of a session page that a pushed URL keeps (the rest are dropped).
_PAGE_PARAMS = frozenset({"page", "per_page", "thread"})
_SECTION_PREFIXES = ("issues_", "subagents_", "usage_", "act_")


def section_paging(page: str = "", per_page: str = "") -> Paging:
    """A section's page from the query text: page 1 and the first of ``SECTION_PAGE_SIZES`` unless valid."""
    return paging_from_text(page, per_page, default=SECTION_PAGE_SIZES[0], sizes=SECTION_PAGE_SIZES)


def clean_key(value: str | None) -> str:
    """An issue key from the query: stripped, upper case, at most ``_KEY_MAX`` characters."""
    return (value or "").strip().upper()[:_KEY_MAX]


@dataclass(frozen=True)
class SectionQuery:
    """One section's URL state: its page and its issue filter.

    Parameters ``<prefix>page``, ``<prefix>per_page`` and ``<prefix>issue`` (an issue key).
    """

    prefix: str
    paging: Paging
    issue: str = ""

    @classmethod
    def read(cls, prefix: str, params: Mapping[str, str], *, legacy: bool = False) -> SectionQuery:
        """The state under *prefix*; with *legacy*, plain ``page``/``per_page`` stand in for missing prefixed ones."""
        page = params.get(f"{prefix}page", params.get("page", "") if legacy else "")
        per_page = params.get(f"{prefix}per_page", params.get("per_page", "") if legacy else "")
        return cls(prefix, section_paging(page, per_page), clean_key(params.get(f"{prefix}issue")))

    def with_paging(self, paging: Paging) -> SectionQuery:
        return SectionQuery(self.prefix, paging, self.issue)

    def filter_pairs(self) -> list[tuple[str, str]]:
        """The filter as query pairs (none without one)."""
        return [(f"{self.prefix}issue", self.issue)] if self.issue else []

    def pairs(self) -> list[tuple[str, str]]:
        """The whole state as query pairs, defaults left out."""
        return self.filter_pairs() + [(f"{self.prefix}{name}", value) for name, value in self.paging.params()]


def page_of(items: Sequence[Any], paging: Paging) -> tuple[list[Any], Paging]:
    """The items of *paging*'s page (moved back to the last page when past the end) and the paging used."""
    paging = clamp_to_last(paging, len(items))
    return list(items[paging.offset : paging.offset + paging.limit]), paging


def pager(
    total: int,
    paging: Paging,
    page_url: str,
    partial_url: str,
    prefix: str,
    query: str = "",
    *,
    prefixed_partial: bool = False,
    select: str = "",
) -> dict[str, Any]:
    """What ``pages/agent_sessions/_pager.html`` renders for one section.

    *query* (urlencoded) holds the other parameters the links keep. The partial
    takes plain ``page``/``per_page`` unless *prefixed_partial*, when it takes
    the page's own prefixed names. *select* is an ``hx-select`` for a partial
    that answers more than the section (the issue's Agents tab).
    """
    return {
        "total": total,
        "paging": paging,
        "page_url": page_url,
        "partial_url": partial_url,
        "prefix": prefix,
        "query": query,
        "min": SECTION_PAGER_MIN,
        "prefixed_partial": prefixed_partial,
        "select": select,
    }


def join_query(*parts: str | Iterable[tuple[str, str]]) -> str:
    """Query strings and lists of pairs joined into one query string (no ``?``)."""
    out = []
    for part in parts:
        text = part if isinstance(part, str) else urlencode(list(part))
        if text:
            out.append(text)
    return "&".join(out)


def with_query(url: str, query: str) -> str:
    return f"{url}?{query}" if query else url


# ---------------------------------------------------------------------------
# The issue filter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionIssue:
    """An issue of the session the reader may see: what the filter suggests and matches."""

    issue_id: int
    key: str
    subject: str


def issue_filter(
    q: SectionQuery,
    issues: Mapping[str, SessionIssue],
    *,
    page_url: str,
    partial_url: str,
    suggest_url: str,
    testid: str,
    keep: Sequence[tuple[str, str]] = (),
    select: str = "",
) -> dict[str, Any]:
    """What ``pages/agent_sessions/_issue_filter.html`` renders: the field, or the chosen issue as a chip.

    *issues* are the session's visible issues by key. A chosen key that is not
    one of them is still shown (it is what the URL says) but labelled by its
    key only, with no subject: nothing about a hidden issue is told.
    *keep* are the other parameters the form sends (the page size).
    """
    name = f"{q.prefix}issue"
    chip = None
    if q.issue:
        found = issues.get(q.issue)
        clear_query = join_query(keep)
        chip = {
            "value": q.issue,
            "label": f"{found.key} {found.subject}" if found else q.issue,
            "clear_url": with_query(page_url, clear_query),
            "clear_hx": with_query(partial_url, clear_query),
        }
    return {
        "name": name,
        "input_id": f"as-filter-{name}",
        "page_url": page_url,
        "partial_url": partial_url,
        "suggest_url": suggest_url,
        "keep": list(keep),
        "chip": chip,
        "testid": testid,
        "select": select,
    }


def suggestions(issues: Iterable[SessionIssue], q: str, offset: int, limit: int) -> list[dict[str, str]]:
    """The issues matching *q* (in the key or the subject, any case), one page, in the given order."""
    needle = q.strip().casefold()
    found = [i for i in issues if not needle or needle in i.key.casefold() or needle in i.subject.casefold()]
    limit = max(1, min(limit, SUGGESTIONS_MAX))
    offset = max(0, offset)
    return [{"key": i.key, "subject": i.subject} for i in found[offset : offset + limit]]


# ---------------------------------------------------------------------------
# URL history
# ---------------------------------------------------------------------------


def _page_param(name: str) -> bool:
    return name in _PAGE_PARAMS or name.startswith(_SECTION_PREFIXES)


def push_url(request: Request, response: Response, page_url: str, owned: str, pairs: Iterable[tuple[str, str]]) -> None:
    """Set ``HX-Push-Url`` on a section partial's *response*: the page URL with the section's new state.

    The parameters of the URL the browser is on (``HX-Current-URL``) are kept,
    except the section's own (those starting with *owned*) and any the page
    does not know; *pairs* are added. Only for an htmx request that is not a
    history restore. The path is always *page_url*, never the header's.
    """
    if request.headers.get("HX-Request") != "true" or request.headers.get("HX-History-Restore-Request"):
        return
    current = request.headers.get("HX-Current-URL", "")
    try:
        kept = [
            (k, v)
            for k, v in parse_qsl(urlsplit(current).query, keep_blank_values=False)
            if _page_param(k) and not k.startswith(owned)
        ]
    except ValueError:
        kept = []
    response.headers["HX-Push-Url"] = prefixed(with_query(page_url, join_query(kept, list(pairs))))


__all__ = [
    "SECTION_PAGER_MIN",
    "SECTION_PAGE_SIZES",
    "SectionQuery",
    "SessionIssue",
    "clean_key",
    "issue_filter",
    "join_query",
    "page_of",
    "pager",
    "push_url",
    "section_paging",
    "suggestions",
    "with_query",
]
