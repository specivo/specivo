"""The query behind issue autocomplete: keys by project key and number, subjects by trigram.

What the typed text matches:

- a key, whole or begun: ``ACME-12`` or ``acme-12`` matches ``ACME-12`` and
  the ``ACME`` issues whose number starts with 12 (``ACME-120``,
  ``ACME-1234``); ``ACME-`` matches every ``ACME`` issue. The key part may be
  the start of a project key: ``ac`` or ``ACM-1`` match the projects whose key
  begins ``AC`` / ``ACM`` (looked up in ``projects``, then compared as
  ``project_key = ANY(...)``). The number is compared as ranges of
  ``sequence_number`` (``12``, ``120-129``, ``1200-1299`` ...), so the
  ``(project_key, sequence_number)`` index serves it. Only ASCII digits count;
- a bare number (``12``): the issues of any project with such a number;
- a bare word of two or more letters and digits (``acme``, ``ac``): the issues
  of the projects whose key begins with it;
- the subject: ``ILIKE '%text%'``, only for text of at least
  :data:`MIN_SUBJECT_TERM` characters, which the trigram index
  ``ix_issues_subject_trgm`` serves. Shorter text matches keys only, or
  nothing when it cannot be one.

An exact key match comes first, then the most recently updated. Visibility is
the caller's (``IssueService.visible_issues_clause`` or the link pickers'
module rule), applied with the match. Matches are read by id first, so a term
that matches nothing does not walk the whole ``updated_at`` index
(:func:`autocomplete_rows`).
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.sql_ids import id_in, values_in
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project

#: The shortest text matched against subjects; a trigram index cannot serve less.
MIN_SUBJECT_TERM = 3

#: Matching issues read by id before the page is sorted; past this a term is common (see ``autocomplete_rows``).
CANDIDATE_CAP = 2000

#: The largest ``sequence_number`` (an ``integer`` column).
_MAX_NUMBER = 2**31 - 1
#: Digits of a number no larger than :data:`_MAX_NUMBER`.
_MAX_DIGITS = len(str(_MAX_NUMBER))
# ASCII only: ``\d`` would admit other scripts' digits ("٠", "０"), which int() reads as numbers.
_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9]*)-([0-9]*)$")
_NUMBER = re.compile(r"^[0-9]+$")
_PROJECT_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9]+$")


@dataclass(frozen=True)
class KeyTerm:
    """A key the text may be the start of: the start of a project key (None: any project) and the digits typed."""

    project_key: str | None
    digits: str


def parse_key_term(text: str) -> KeyTerm | None:
    """The key *text* may begin, or None when it cannot be one."""
    if match := _KEY.match(text):
        return KeyTerm(match[1].upper(), match[2])
    if _NUMBER.match(text):
        return KeyTerm(None, text)
    if _PROJECT_KEY.match(text):
        return KeyTerm(text.upper(), "")
    return None


def number_ranges(digits: str) -> list[tuple[int, int]]:
    """The ``sequence_number`` ranges whose numbers start with *digits* (none for a leading zero or too many digits)."""
    if not digits or digits.startswith("0") or len(digits) > _MAX_DIGITS or not digits.isascii():
        return []
    low, width = int(digits), 1
    if low <= 0:
        return []
    ranges: list[tuple[int, int]] = []
    while low <= _MAX_NUMBER:
        ranges.append((low, min(low + width - 1, _MAX_NUMBER)))
        low, width = low * 10, width * 10
    return ranges


def _key_clauses(
    term: KeyTerm, project_keys: list[str] | None
) -> tuple[ColumnElement[bool], ColumnElement[bool] | None] | None:
    """``(matches, exact)`` for *term* and the project keys its key part begins; None when no issue can match."""
    parts: list[ColumnElement[bool]] = []
    if term.project_key is not None:
        if not project_keys:
            return None
        parts.append(values_in(Issue.project_key, project_keys))
    if not term.digits:
        return and_(*parts), None
    ranges = number_ranges(term.digits)
    if not ranges:
        return None
    parts.append(or_(*(Issue.sequence_number.between(low, high) for low, high in ranges)))
    exact = Issue.sequence_number == int(term.digits)
    if term.project_key is not None:
        exact = and_(Issue.project_key == term.project_key, exact)
    return and_(*parts), exact


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _keys_beginning(session: AsyncSession, prefix: str) -> list[str]:
    """The project keys that start with *prefix* (keys are ``[A-Z0-9]``, so it holds no LIKE wildcard)."""
    return list((await session.scalars(select(Project.key).where(Project.key.like(f"{prefix}%")))).all())


async def _filters(
    session: AsyncSession, query: str, visibility: ColumnElement[bool] | None, project_keys: Collection[str] | None
) -> tuple[list[ColumnElement[bool]], ColumnElement[bool] | None, bool] | None:
    """``(where, exact key, whether text was typed)`` for *query*; None when nothing can match."""
    text = query.strip()
    where: list[ColumnElement[bool]] = []
    exact: ColumnElement[bool] | None = None
    if text:
        matches: list[ColumnElement[bool]] = []
        term = parse_key_term(text)
        key = None
        if term is not None:
            begun = await _keys_beginning(session, term.project_key) if term.project_key is not None else None
            key = _key_clauses(term, begun)
        if key is not None:
            matches.append(key[0])
            exact = key[1]
        if len(text) >= MIN_SUBJECT_TERM:
            matches.append(Issue.subject.ilike(f"%{_escape_like(text)}%", escape="\\"))
        if not matches:
            return None
        where.append(or_(*matches))
    if project_keys is not None:
        where.append(Issue.project_key.in_(sorted(project_keys)))
    if visibility is not None:
        where.append(visibility)
    return where, exact, bool(text)


def _page(where: list[ColumnElement[bool]], exact: ColumnElement[bool] | None, limit: int, offset: int) -> Any:
    order: list[Any] = [] if exact is None else [case((exact, 0), else_=1)]
    return (
        select(
            func.concat(Issue.project_key, "-", Issue.sequence_number).label("display_key"),
            Issue.project_key,
            Issue.subject,
            IssueStatus.name.label("status_name"),
        )
        .join(IssueStatus, Issue.status_id == IssueStatus.id)
        .where(*where)
        .order_by(*order, Issue.updated_at.desc(), Issue.id.desc())
        .offset(offset)
        .limit(limit)
    )


async def autocomplete_rows(
    session: AsyncSession,
    query: str,
    visibility: ColumnElement[bool] | None,
    *,
    limit: int,
    offset: int = 0,
    project_keys: Collection[str] | None = None,
) -> list[Any]:
    """The page of issues *query* matches among those *visibility* admits (``display_key``, ``subject`` ...).

    With *project_keys* the search is narrowed to those projects, and an empty
    *query* lists their most recently updated issues.

    Typed text is matched in two steps, so neither a rare nor a common term
    reads the whole table: the matching ids are read first through the key and
    trigram indexes, at most :data:`CANDIDATE_CAP`; when there are no more, the
    page is sorted from those ids alone. A term matching more issues than that
    is common enough that walking ``updated_at`` newest first finds a page
    quickly. Either way the page is the same.
    """
    filters = await _filters(session, query, visibility, project_keys)
    if filters is None:
        return []
    where, exact, typed = filters
    if typed:
        ids = (await session.execute(select(Issue.id).where(*where).limit(CANDIDATE_CAP + 1))).scalars().all()
        if len(ids) <= CANDIDATE_CAP:
            if not ids:
                return []
            where = [id_in(Issue.id, ids)]
    return list((await session.execute(_page(where, exact, limit, offset))).all())
