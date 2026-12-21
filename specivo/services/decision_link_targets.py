"""Suggestions for the "Issue or page" picker of a decision page: issues and wiki pages to link to.

The decision link form takes an issue (``ACME-12``) or a wiki page
(``wiki:ACME/page-name``), so its picker offers both:

- **Issues** as the issue pickers offer them (``IssueService.autocomplete``
  with the module gate): only issues the reader may see, in projects with
  issue tracking on. Under two typed characters, only this project's issues
  (its most recently updated ones while nothing is typed).
- **Wiki pages** of this project's wiki, when the reader may read it
  (``readable_wiki_projects``): live pages whose title or slug holds the
  text, alphabetically. A typed ``wiki:`` prefix (``wiki:ACME/des``) offers
  pages only, matched by what follows the key; another project's key offers
  none.

Each suggestion is the ref the form takes and a title. When both kinds
match, pages keep at least half of the rows. An issue or a page the reader
may not open is never named.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import func, or_, select

from specivo.models.wiki import Wiki, WikiPage
from specivo.services.issue_service import IssueService
from specivo.services.wiki_read_rule import readable_wiki_projects

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

#: Issue text shorter than this searches only the decision's own project (the issue search's own minimum).
_ISSUE_QUERY_MIN = 2
_WIKI_PREFIX = "wiki:"


@dataclass(frozen=True, slots=True)
class LinkTarget:
    #: The ref the link form takes: ``ACME-12`` or ``wiki:ACME/page-name``.
    key: str
    subject: str
    type: Literal["issue", "wiki_page"]


def _page_term(query: str, project_key: str) -> tuple[str | None, bool]:
    """The text to match page titles and slugs with, and whether the query asked for pages (``wiki:``).

    ``wiki:KEY/text`` and ``wiki:KEY`` name a wiki; one other than this project's matches nothing (None),
    rather than suggesting this project's pages under a key the reader did not type.
    """
    if not query.lower().startswith(_WIKI_PREFIX):
        return query, False
    rest = query[len(_WIKI_PREFIX) :]
    key, slash, term = rest.partition("/")
    if not slash and key.upper() != project_key.upper():
        # "wiki:des": no key yet, the text is the term (unless it is the start of this project's key).
        return ("" if project_key.upper().startswith(key.upper()) else key), True
    if key.upper() != project_key.upper():
        return None, True
    return term, True


async def _issues(session: AsyncSession, reader: User, project: Project, query: str, limit: int) -> list[LinkTarget]:
    wide = len(query) >= _ISSUE_QUERY_MIN
    rows = await IssueService().autocomplete(
        session, query, reader, limit=limit, project_keys=None if wide else [project.key], module_gate=True
    )
    return [LinkTarget(row["key"], row["subject"], "issue") for row in rows]


async def _pages(session: AsyncSession, reader: User, project: Project, term: str, limit: int) -> list[LinkTarget]:
    if project.id not in await readable_wiki_projects(session, reader, {project.id}):
        return []
    stmt = (
        select(WikiPage.title, WikiPage.slug)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(Wiki.project_id == project.id, WikiPage.deleted_at.is_(None))
        .order_by(func.lower(WikiPage.title), WikiPage.id)
        .limit(limit)
    )
    if term:
        stmt = stmt.where(
            or_(WikiPage.title.icontains(term, autoescape=True), WikiPage.slug.icontains(term, autoescape=True))
        )
    return [
        LinkTarget(f"{_WIKI_PREFIX}{project.key}/{slug}", title, "wiki_page")
        for title, slug in await session.execute(stmt)
    ]


async def suggest(session: AsyncSession, reader: User, project: Project, query: str, limit: int) -> list[LinkTarget]:
    """At most *limit* issues and pages for *query* (see the module docstring); the caller checked the reader."""
    query = query.strip()
    term, pages_first = _page_term(query, project.key)
    pages = [] if term is None else await _pages(session, reader, project, term.strip(), limit)
    if pages_first:
        return pages
    issues = await _issues(session, reader, project, query, limit)
    shown_pages = pages[: max(limit - len(issues), limit // 2)]
    return [*issues[: limit - len(shown_pages)], *shown_pages]
