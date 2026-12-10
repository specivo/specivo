"""The dry-run count of a glossary term: how many issues and pages the caller may see it would match.

``GET /projects/{key}/glossary/match-count/`` (``manage_glossary``: it helps
someone writing an alias judge it before saving). Nothing is stored.

- **Visibility**: only issues the caller may see (``view_issues``, the
  private-issue rule) and live pages of a wiki they may read are read, so
  the count says nothing about the rest.
- **Cost**: a prefilter in SQL keeps the rows that hold the term's longest
  word (NFKC, lower case; no prefilter where PostgreSQL may fold case
  differently from the matcher, see :func:`prefilter_needle`). At most
  ``MAX_ROWS_SCANNED`` rows of each kind are matched (``capped`` then), and
  the matching runs in a worker thread, off the event loop.
"""

from __future__ import annotations

import asyncio
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, literal_column, or_, select, true

from specivo.models.issue import Issue
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.glossary_matcher import CompiledTerms, TermSpec, compile_terms, find_matches
from specivo.services.glossary_matching import BATCH_SIZE
from specivo.services.glossary_text import issue_text, page_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

#: The most rows of each kind (issues, pages) one count matches.
MAX_ROWS_SCANNED = 5_000


@dataclass(frozen=True, slots=True)
class MatchCount:
    """How many issues and wiki pages the reader may see a term matches; ``capped`` when the scan stopped early."""

    issues: int
    wiki_pages: int
    capped: bool = False

    @property
    def total(self) -> int:
        return self.issues + self.wiki_pages


def prefilter_needle(term: str) -> tuple[str, bool] | None:
    """The word of *term* every matching text holds, and whether to compare it in lower case; None: no prefilter.

    A word without case (Thai, Chinese) is compared as it is; an ASCII word in
    lower case (the text with "ß" spelt "ss" first, as Python folds it); a
    word with other cased letters has no prefilter, since PostgreSQL's
    ``lower`` may not fold it as Python does.
    """
    word = max(unicodedata.normalize("NFKC", term).split(), key=len)
    if word.lower() == word.upper():
        return word, False
    if word.isascii():
        return word.lower(), True
    return None


def _holds(column: Any, needle: tuple[str, bool] | None) -> Any:
    if needle is None:
        return true()
    # The normal form is a keyword of ``normalize``, not a value.
    text = func.normalize(func.coalesce(column, ""), literal_column("NFKC"))
    if needle[1]:
        text = func.lower(func.replace(func.replace(text, "ẞ", "ss"), "ß", "ss"))
    return func.strpos(text, needle[0]) > 0


def _count_texts(texts: list[str], compiled: CompiledTerms) -> int:
    return sum(1 for text in texts if find_matches(text, compiled))


async def _count(
    session: AsyncSession, stmt: Callable[[int], Any], text_of: Callable[[Any], str], compiled: CompiledTerms
) -> tuple[int, bool]:
    """Run *stmt* (id first) in keyset batches; how many rows' text matches, and whether the cap stopped it."""
    found = scanned = last = 0
    while scanned < MAX_ROWS_SCANNED:
        limit = min(BATCH_SIZE, MAX_ROWS_SCANNED - scanned)
        rows = (await session.execute(stmt(last).limit(limit))).all()
        found += await asyncio.to_thread(_count_texts, [text_of(row) for row in rows], compiled)
        scanned += len(rows)
        if len(rows) < limit:
            return found, False
        last = rows[-1][0]
    return found, True


def _page_stmt(project_id: int, needle: tuple[str, bool] | None) -> Callable[[int], Any]:
    latest = (
        select(WikiContent.page_id, func.max(WikiContent.version).label("version"))
        .join(WikiPage, WikiPage.id == WikiContent.page_id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(Wiki.project_id == project_id)
        .group_by(WikiContent.page_id)
        .subquery()
    )

    def stmt(last: int) -> Any:
        return (
            select(WikiPage.id, WikiPage.title, WikiContent.text)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .outerjoin(latest, latest.c.page_id == WikiPage.id)
            .outerjoin(WikiContent, and_(WikiContent.page_id == WikiPage.id, WikiContent.version == latest.c.version))
            .where(
                Wiki.project_id == project_id,
                WikiPage.deleted_at.is_(None),
                WikiPage.id > last,
                or_(_holds(WikiPage.title, needle), _holds(WikiContent.text, needle)),
            )
            .order_by(WikiPage.id)
        )

    return stmt


def _issue_stmt(project_id: int, needle: tuple[str, bool] | None, clause: Any) -> Callable[[int], Any]:
    def stmt(last: int) -> Any:
        query = (
            select(Issue.id, Issue.subject, Issue.description)
            .where(
                Issue.project_id == project_id,
                Issue.id > last,
                or_(_holds(Issue.subject, needle), _holds(Issue.description, needle)),
            )
            .order_by(Issue.id)
        )
        return query.where(clause) if clause is not None else query

    return stmt


async def count_matches(
    session: AsyncSession, reader: User, project: Project, term: str, *, match_case: bool = False
) -> MatchCount:
    """How many issues and live pages of *project* that *reader* may see *term* would match (nothing is stored)."""
    from specivo.services.entity_link_nodes import HubReader
    from specivo.services.glossary_terms import prepare_term

    prepared = prepare_term(term, match_case=match_case, field="term")
    compiled = compile_terms([TermSpec(0, prepared.term, match_case)])
    needle = prefilter_needle(prepared.term)
    hubs = HubReader(session, reader)
    issues = pages = 0
    capped_issues = capped_pages = False
    if await hubs.issues_readable(project.id):
        stmt = _issue_stmt(project.id, needle, await hubs.issue_clause())
        issues, capped_issues = await _count(session, stmt, lambda row: issue_text(row[1], row[2]), compiled)
    if await hubs.wiki_readable(project.id):
        stmt = _page_stmt(project.id, needle)
        pages, capped_pages = await _count(session, stmt, lambda row: page_text(row[1], row[2]), compiled)
    return MatchCount(issues=issues, wiki_pages=pages, capped=capped_issues or capped_pages)
