"""Excerpts and last-change times of the items a context pack lists.

What an item shows of itself (wiki "Graph Improvements", heading "10. Context pack"):

- a wiki page: the section that names the root (its key, ref or title) when
  there is one (``markdown_sections``), else the page's beginning;
- an issue: the start of its description (its subject is the line's title);
- a decision: the start of its statement;
- a concept: the passage of the root that mentions it.

Each excerpt is one line of plain text (``link_suggestion_service.plain_preview``),
at most ``CONTEXT_PACK_EXCERPT_CHARS`` characters, so the same item always gives
the same excerpt. Only the item's own text is read (a page's latest version,
an issue's description, a decision's statement), never a comment: a private
note can never reach an excerpt. :func:`load_texts` is called only with items
the reader's graph read has already let through.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import String, func, literal, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import CONTEXT_PACK_EXCERPT_CHARS
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.wiki import WikiContent, WikiPage
from specivo.services.entity_link_model import NodeKey
from specivo.services.entity_link_types import DECISION, ISSUE, WIKI_PAGE
from specivo.services.link_suggestion_previews import plain_preview
from specivo.services.markdown_sections import split_into_sections

#: Names shorter than this are not looked for in a page (a two-letter title would match anywhere).
_MIN_NAME_CHARS = 3


@dataclass(frozen=True, slots=True)
class ItemText:
    """An item's own Markdown text and when it last changed."""

    text: str
    updated_at: datetime | None


def excerpt_of(text: str | None, limit: int = CONTEXT_PACK_EXCERPT_CHARS) -> str:
    """The beginning of *text* as one line of plain text."""
    return plain_preview(text, limit)


def names_pattern(names: Iterable[str]) -> re.Pattern[str] | None:
    """A case-insensitive pattern for any of *names* as a whole word; None when none is long enough."""
    usable = sorted({name.strip() for name in names if name and len(name.strip()) >= _MIN_NAME_CHARS}, key=len)
    if not usable:
        return None
    alternatives = "|".join(re.escape(name) for name in reversed(usable))
    return re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])", re.IGNORECASE)


def page_excerpt(text: str | None, names: Iterable[str], limit: int = CONTEXT_PACK_EXCERPT_CHARS) -> str:
    """The first section of a page *text* that names the root (any of *names*), else its beginning.

    A section is its heading line and its body (``markdown_sections``); the
    lead before the first heading counts as a section too.
    """
    if not text:
        return ""
    pattern = names_pattern(names)
    if pattern is not None:
        for section in split_into_sections(text):
            chunk = "\n".join(part for part in (section["heading"], section["body"]) if part)
            if pattern.search(chunk):
                return plain_preview(chunk, limit)
    return plain_preview(text, limit)


async def load_texts(
    session: AsyncSession, nodes: Sequence[NodeKey], *, bodies: bool = True, as_of: datetime | None = None
) -> dict[NodeKey, ItemText]:
    """The own text and last change of the issues, wiki pages and decisions among *nodes*, one query per type.

    Without *bodies* only the last change is read (the text is ""): enough to
    rank. Read *as_of* a time, a page's text is its last version saved by then;
    an issue's description or a decision's statement changed since is not kept
    as it was, so such an item has no text (rather than one written later).
    """
    by_type: dict[str, set[int]] = defaultdict(set)
    for node_type, node_id in nodes:
        if node_type in _READERS:
            by_type[node_type].add(int(node_id))
    out: dict[NodeKey, ItemText] = {}
    for node_type, ids in by_type.items():
        out.update(await _READERS[node_type](session, ids, bodies, as_of))
    return out


#: The most of a text read for its excerpt: a page's section naming the root is looked for in this much.
PAGE_TEXT_CHARS = 64_000
#: An issue's description or a decision's statement: only its beginning is quoted.
ITEM_TEXT_CHARS = 4_000


def _then(text: str | None, updated: datetime | None, bodies: bool, as_of: datetime | None) -> str:
    if not bodies or (as_of is not None and updated is not None and updated > as_of):
        return ""
    return text or ""


async def _issue_texts(
    session: AsyncSession, ids: set[int], bodies: bool, as_of: datetime | None
) -> dict[NodeKey, ItemText]:
    body = func.left(Issue.description, ITEM_TEXT_CHARS) if bodies else literal(None, String)
    rows = await session.execute(select(Issue.id, body, Issue.updated_at).where(Issue.id.in_(ids)))
    return {(ISSUE, row_id): ItemText(_then(text, updated, bodies, as_of), updated) for row_id, text, updated in rows}


async def _page_texts(
    session: AsyncSession, ids: set[int], bodies: bool, as_of: datetime | None
) -> dict[NodeKey, ItemText]:
    if not bodies:
        times = await session.execute(select(WikiPage.id, WikiPage.updated_at).where(WikiPage.id.in_(ids)))
        return {(WIKI_PAGE, row_id): ItemText("", updated) for row_id, updated in times}
    text = func.left(WikiContent.text, PAGE_TEXT_CHARS).label("text")
    versions = select(WikiContent.page_id, text).where(WikiContent.page_id.in_(ids))
    if as_of is not None:
        versions = versions.where(WikiContent.created_at <= as_of)
    latest = (
        versions.order_by(WikiContent.page_id, WikiContent.version.desc())
        .ext(distinct_on(WikiContent.page_id))
        .subquery()
    )
    rows = await session.execute(
        select(WikiPage.id, latest.c.text, WikiPage.updated_at)
        .outerjoin(latest, latest.c.page_id == WikiPage.id)
        .where(WikiPage.id.in_(ids))
    )
    return {(WIKI_PAGE, row_id): ItemText(text or "", updated) for row_id, text, updated in rows}


async def _decision_texts(
    session: AsyncSession, ids: set[int], bodies: bool, as_of: datetime | None
) -> dict[NodeKey, ItemText]:
    body = func.left(Decision.statement, ITEM_TEXT_CHARS) if bodies else literal(None, String)
    rows = await session.execute(select(Decision.id, body, Decision.updated_at).where(Decision.id.in_(ids)))
    return {
        (DECISION, row_id): ItemText(_then(text, updated, bodies, as_of), updated) for row_id, text, updated in rows
    }


_READERS = {ISSUE: _issue_texts, WIKI_PAGE: _page_texts, DECISION: _decision_texts}
