"""Plain text previews of the issues and wiki pages suggested in the links panel."""

from __future__ import annotations

import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.link_suggestion import ITEM_ISSUE, ITEM_WIKI_PAGE
from specivo.models.wiki import WikiContent
from specivo.services.wiki_utils import WIKI_LINK_RE

Item = tuple[str, int]


# Markdown that a one-paragraph preview drops or flattens, applied in this order.
_FENCE_RE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.MULTILINE | re.DOTALL)
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>\n]+>")
_LINE_MARK_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+\[[ xX]\]\s+|[-*+]\s+|\d+[.)]\s+|\|)", re.MULTILINE)
_RULE_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$|^\s*\|?\s*:?-{3,}.*$", re.MULTILINE)
_EMPHASIS_RE = re.compile(r"(\*{1,3}|_{2,3}|~~|`+)")


def plain_preview(text: str | None, limit: int) -> str:
    """The start of a Markdown text as one line of plain text, at most *limit* characters.

    Code blocks and images are dropped; links, wiki links, headings, list and
    quote marks and emphasis are reduced to their words. A cut ends at a word
    boundary with an ellipsis.
    """
    if not text:
        return ""
    clean = _FENCE_RE.sub(" ", text)
    clean = _IMAGE_RE.sub(" ", clean)
    clean = WIKI_LINK_RE.sub(lambda m: m.group(2) or m.group(1), clean)
    clean = _MD_LINK_RE.sub(r"\1", clean)
    clean = _HTML_TAG_RE.sub(" ", clean)
    clean = _RULE_RE.sub(" ", clean)
    clean = _LINE_MARK_RE.sub("", clean)
    clean = clean.replace("|", " ")
    clean = _EMPHASIS_RE.sub("", clean)
    clean = " ".join(clean.split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0] if " " in clean[:limit] else clean[:limit]
    return cut.rstrip(" ,.;:-") + "…"


async def item_previews(session: AsyncSession, items: Iterable[Item], limit: int) -> dict[Item, str]:
    """A plain-text preview of each issue (its description) and page (its current text)."""
    wanted = set(items)
    issue_ids = sorted(i for t, i in wanted if t == ITEM_ISSUE)
    page_ids = sorted(i for t, i in wanted if t == ITEM_WIKI_PAGE)
    out: dict[Item, str] = {}
    if issue_ids:
        rows = await session.execute(select(Issue.id, Issue.description).where(Issue.id.in_(issue_ids)))
        out.update({(ITEM_ISSUE, rid): plain_preview(body, limit) for rid, body in rows})
    if page_ids:
        rows = await session.execute(
            select(WikiContent.page_id, WikiContent.text)
            .where(WikiContent.page_id.in_(page_ids))
            .ext(distinct_on(WikiContent.page_id))
            .order_by(WikiContent.page_id, WikiContent.version.desc())
        )
        out.update({(ITEM_WIKI_PAGE, pid): plain_preview(body, limit) for pid, body in rows})
    return out
