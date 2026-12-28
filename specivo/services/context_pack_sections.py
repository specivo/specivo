"""The context pack's built-in sections, registered in order with their share of the budget.

========== ===== ============================================================
Section    Share Items
========== ===== ============================================================
specs       35 % wiki pages (needs the wiki module in the root's project)
decisions   15 % decisions of the decision log
issues      25 % issues (needs issue tracking in the root's project)
passages    15 % quotes of meetings and chats about the root (``context_pack_passages``)
glossary     5 % concepts the root mentions (curated ones always, extracted ones
                 with concept extraction on, as the link graph shows them)
people       5 % people ranked over the neighbourhood (``who_knows.rank_people``)
suggested    -   AI level 1: open suggested links to the root; only the
                 budget the others left, never counted as links
========== ===== ============================================================

Every section ranks its items best first (score, then ref). An item comes
only from the neighbourhood the reader's graph reads returned
(``context_pack_gather``), so nothing hidden can reach a section.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from specivo.core.constants import CONTEXT_PACK_PEOPLE_MAX
from specivo.services import context_pack_score as scoring
from specivo.services.context_pack_budget import estimate_tokens
from specivo.services.context_pack_excerpt import excerpt_of
from specivo.services.context_pack_gather import Candidate
from specivo.services.context_pack_model import PackContext, PackItem, Section, register_section
from specivo.services.entity_link_concepts import NODE_CONCEPT
from specivo.services.entity_link_types import CONVERSATION, DECISION, ISSUE, MEETING, WIKI_PAGE

SPECS = "specs"
DECISIONS = "decisions"
ISSUES = "issues"
PASSAGES = "passages"
GLOSSARY = "glossary"
PEOPLE = "people"
SUGGESTED = "suggested"

#: People the neighbourhood of the people section (and of ``who_knows``) looks at: the root and this many items.
PEOPLE_NEIGHBOURHOOD = 20


def line_tokens(item: PackItem) -> int:
    """What a line costs: its ref, title, status, why and excerpt, as characters / 4."""
    parts = [item.ref, item.title, item.status or "", " ".join(item.why), item.excerpt]
    return estimate_tokens(" ".join(part for part in parts if part))


def base_score(ctx: PackContext, candidate: Candidate) -> float:
    """``kind_weight x confidence x recency x hop`` of a linked candidate."""
    return scoring.path_score(
        candidate.steps,
        to_decision=candidate.key[0] == DECISION,
        last_change=last_change(ctx, candidate),
        now=ctx.now,
    )


def last_change(ctx: PackContext, candidate: Candidate) -> Any:
    """The item's last change; read ``as_of`` a time, a later change is unknown then, so the link's time counts."""
    text = ctx.texts.get(candidate.key)
    updated = text.updated_at if text is not None else None
    as_of = ctx.window.as_of
    if updated is not None and (as_of is None or updated <= as_of):
        return updated
    return candidate.at


def ranked(ctx: PackContext, candidates: Sequence[Candidate]) -> list[tuple[float, Candidate]]:
    """*candidates* with their score (similarity bonus included at AI level 1), best first, ties by ref."""
    scored = [(scoring.total(base_score(ctx, c), ctx.centred.get(c.key) if ctx.level else None), c) for c in candidates]
    scored.sort(key=lambda pair: scoring.order_key(pair[0], pair[1].node.ref))
    return scored


def make_item(ctx: PackContext, candidate: Candidate, score: float, excerpt: str) -> PackItem:
    node = candidate.node
    last = candidate.steps[-1] if candidate.steps else None
    item = PackItem(
        ref=node.ref,
        type=node.type,
        title=node.title,
        status=node.status,
        url=node.url,
        updated_at=last_change(ctx, candidate),
        why=candidate.why,
        provenance=last.provenance if last is not None else None,
        state="unconfirmed (similarity)" if candidate.suggested else scoring.state(candidate.steps),
        score=score,
        hop=candidate.hop,
        excerpt=excerpt,
        suggested=candidate.suggested,
    )
    item.tokens = line_tokens(item)
    return item


def quoting_own_text(ctx: PackContext, candidate: Candidate, score: float) -> PackItem:
    """The line of an issue, page or decision, its excerpt still unread (``context_pack_bodies`` reads it)."""
    item = make_item(ctx, candidate, score, "")
    item.body = candidate.key
    return item


async def _linked(ctx: PackContext, node_type: str) -> list[PackItem]:
    return [quoting_own_text(ctx, candidate, score) for score, candidate in ranked(ctx, ctx.hood.of_type(node_type))]


async def collect_specs(ctx: PackContext) -> list[PackItem]:
    return await _linked(ctx, WIKI_PAGE)


async def collect_decisions(ctx: PackContext) -> list[PackItem]:
    return await _linked(ctx, DECISION)


async def collect_issues(ctx: PackContext) -> list[PackItem]:
    return await _linked(ctx, ISSUE)


async def collect_passages(ctx: PackContext) -> list[PackItem]:
    """Quotes of the meetings and chats linked to the root, for those the reader may open."""
    from specivo.services.context_pack_passages import collect

    return await collect(ctx)


async def collect_glossary(ctx: PackContext) -> list[PackItem]:
    """The concepts the root mentions; the excerpt is the root's own passage that mentions each."""
    return [
        make_item(ctx, candidate, score, excerpt_of(candidate.passage))
        for score, candidate in ranked(ctx, ctx.hood.of_type(NODE_CONCEPT))
    ]


def neighbourhood_items(ctx: PackContext, limit: int = PEOPLE_NEIGHBOURHOOD) -> list[Any]:
    """The root and its best *limit* linked issues, pages, meetings and chats: whose people the people section ranks."""
    linked = ranked(ctx, ctx.hood.of_type(ISSUE, WIKI_PAGE, MEETING, CONVERSATION))
    return [ctx.root, *(candidate.key for _score, candidate in linked[:limit])]


async def collect_people(ctx: PackContext) -> list[PackItem]:
    """People ranked by their edges to the neighbourhood: the assignee always, the people edges the project shows.

    Read in the pack's window: ``as_of`` a time, only the contributions made and the assignees set by then.
    """
    from specivo.services.entity_link_nodes import KIND_ASSIGNED_TO
    from specivo.services.entity_link_people import people_edge_kinds
    from specivo.services.who_knows import rank_people

    kinds = people_edge_kinds(ctx.project.settings) | {KIND_ASSIGNED_TO}
    ranked_people = await rank_people(
        ctx.session, ctx.user, neighbourhood_items(ctx), kinds, CONTEXT_PACK_PEOPLE_MAX, window=ctx.window
    )
    items: list[PackItem] = []
    for person in ranked_people.people:
        kinds_seen = sorted({kind for evidence in person["evidence"] for kind in evidence["kinds"]})
        item = PackItem(
            ref=person["user"],
            type="user",
            title=person["name"],
            # ``active`` is None when the reader may not be told (``shows_status``).
            status="inactive" if person["active"] is False else None,
            url=None,
            updated_at=None,
            why=kinds_seen,
            provenance=None,
            state="confirmed",
            score=float(person["score"]),
            hop=1,
            excerpt="",
        )
        item.tokens = line_tokens(item)
        items.append(item)
    return items


async def collect_suggested(ctx: PackContext) -> list[PackItem]:
    """Open suggested links to the root, closest first.

    One scale for all of them: the centred cosine when every one has a finite
    value, else the raw cosine of the suggestion (a missing or NaN value counts 0).
    """
    candidates = ctx.hood.of_type(ISSUE, WIKI_PAGE, suggested=True)
    centred = all(_finite(ctx.centred.get(c.key)) for c in candidates)
    scored: list[tuple[float, Candidate]] = []
    for candidate in candidates:
        value = ctx.centred.get(candidate.key) if centred else candidate.similar_score
        scored.append((round(value, scoring.SCORE_DIGITS) if value is not None and _finite(value) else 0.0, candidate))
    scored.sort(key=lambda pair: scoring.order_key(pair[0], pair[1].node.ref))
    return [quoting_own_text(ctx, candidate, score) for score, candidate in scored]


#: The gaps of a ``suggested`` section that cannot be filled: no embedding model, or a read as of a past time.
GAP_AI_OFF = "ai_level_0"
GAP_AS_OF = "as_of"


def _level_one(ctx: PackContext) -> bool | str:
    if ctx.level >= 1:
        return True
    return GAP_AS_OF if ctx.window.as_of is not None else GAP_AI_OFF


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


def register_builtin_sections() -> None:
    """The built-in sections, in order (idempotent: registering again keeps each in its place)."""
    for section in (
        Section(SPECS, 0.35, collect_specs, module="wiki"),
        Section(DECISIONS, 0.15, collect_decisions),
        Section(ISSUES, 0.25, collect_issues, module="issue_tracking"),
        Section(PASSAGES, 0.15, collect_passages),
        Section(GLOSSARY, 0.05, collect_glossary),
        Section(PEOPLE, 0.05, collect_people),
        Section(SUGGESTED, 0.0, collect_suggested, applies=_level_one),
    ):
        register_section(section)


register_builtin_sections()
