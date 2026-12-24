"""Context pack: what to read before working on an issue, a wiki page or a decision, best first, within a budget.

:func:`build` answers one call of ``GET /api/v1/context-pack/`` and of the MCP
tool ``specivo_context_pack``, and is what the Context panel renders. Design:
wiki "Knowledge Meetings and Scheduling - Graph Improvements", heading
"10. Context pack".

1. **Root.** :func:`resolve_pack_root`: an issue (``ACME-12``), a wiki page
   (``wiki:ACME/slug``) or a decision (``decision:ACME/3``) the reader may
   open. One the reader may not open answers exactly like a missing one (404
   ``not_found``, the same message); a text that is no ref of those types is
   422 on ``ref``, judged on the text alone.
2. **Neighbourhood** (``context_pack_gather``): two link graph reads for the
   reader, so nothing hidden enters anywhere, not even a count.
3. **Ranking** (``context_pack_score``): ``kind_weight x confidence x recency
   x hop + similarity_bonus``; ties break on the ref. AI level 1 (a default
   embedding model) adds the bonus from the stored document vectors and the
   ``suggested`` section. No model is ever called.
4. **Sections** (``context_pack_model.SECTIONS``, ``context_pack_sections``),
   each ranked, with excerpts (``context_pack_excerpt``), whose bodies are
   read only for the lines the budget may keep (``context_pack_bodies``).
5. **Budget** (``context_pack_budget``): each section's share, unused share
   flowing on, ``omitted`` per section; tokens are characters / 4.

The pack is computed per reader at read time and never cached. ``window``
passes through to the graph reads (``as_of``: what existed then, and no
suggestions; ``since`` / ``until``: only the edges made in that period).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    CONTEXT_PACK_DEFAULT_BUDGET,
    CONTEXT_PACK_MAX_BUDGET,
    CONTEXT_PACK_MIN_BUDGET,
    CONTEXT_PACK_SECTION_MAX_ITEMS,
    SIMILAR_LINKS_MIN_ITEMS,
)
from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.time_window import TimeWindow
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.context_pack_bodies import read_bodies
from specivo.services.context_pack_budget import allocate
from specivo.services.context_pack_excerpt import load_texts
from specivo.services.context_pack_gather import Neighbourhood, gather
from specivo.services.context_pack_model import (
    SECTIONS,
    ContextPack,
    Gap,
    PackContext,
    PackItem,
    PackSection,
    Section,
)
from specivo.services.context_pack_sections import neighbourhood_items
from specivo.services.entity_link_model import NodeKey
from specivo.services.entity_link_refs import RefError
from specivo.services.entity_link_types import DECISION, ISSUE, WIKI_PAGE, format_item_ref, parse_item_ref

#: The item types a pack can start from.
ROOT_TYPES = frozenset({ISSUE, WIKI_PAGE, DECISION})
#: The gap of a section whose project module is off in the root's project.
GAP_MODULE_OFF = "module_off"


def check_budget(budget_tokens: int) -> int:
    """*budget_tokens* when it is within the bounds; 422 on ``budget_tokens`` otherwise."""
    if not CONTEXT_PACK_MIN_BUDGET <= budget_tokens <= CONTEXT_PACK_MAX_BUDGET:
        raise ValidationError(
            f"budget_tokens must be between {CONTEXT_PACK_MIN_BUDGET} and {CONTEXT_PACK_MAX_BUDGET}",
            field="budget_tokens",
        )
    return budget_tokens


def check_sections(names: Iterable[str] | None) -> list[str]:
    """The sections asked for, in registry order (all of them for None); 422 on ``sections`` for an unknown one."""
    if names is None:
        return list(SECTIONS)
    wanted = {name.strip().lower() for name in names if name and name.strip()}
    unknown = sorted(wanted - SECTIONS.keys())
    if unknown or not wanted:
        raise ValidationError(f"sections are some of: {', '.join(SECTIONS)}", field="sections")
    return [name for name in SECTIONS if name in wanted]


async def resolve_pack_root(session: AsyncSession, user: User, ref: str) -> NodeKey:
    """The issue, wiki page or decision *ref* names, if *user* may open it; see the module docstring."""
    from specivo.services.entity_link_service import resolve_root

    text = (ref or "").strip()
    try:
        parsed = parse_item_ref(text)
    except RefError as exc:
        raise ValidationError(str(exc), field="ref") from None
    if parsed.type not in ROOT_TYPES or parsed.anchor is not None:
        raise ValidationError("ref is an issue (ACME-12), a wiki page (wiki:ACME/slug) or a decision", field="ref")
    try:
        root = await resolve_root(session, user, text)
    except NotFoundError, PermissionDeniedError, AnonymousAccessDeniedError:
        # The anonymous reader is refused a private project's wiki with a 401: answer as for a missing one.
        raise NotFoundError(f"{format_item_ref(parsed)} not found") from None
    if root[0] not in ROOT_TYPES:
        raise NotFoundError(f"{format_item_ref(parsed)} not found")
    return root


async def level_of(session: AsyncSession, window: TimeWindow) -> int | None:
    """The default embedding model's id at AI level 1, None at level 0 (and for a read ``as_of`` a time)."""
    if window.as_of is not None:
        return None
    from specivo.services.link_suggestion_service import default_model_id

    return await default_model_id(session)


async def context_of(
    session: AsyncSession,
    user: User,
    root: NodeKey,
    *,
    window: TimeWindow | None = None,
    now: datetime | None = None,
    ai: bool = True,
) -> PackContext:
    """Everything the sections rank, for *user*: the neighbourhood, its last changes and, at level 1, the cosines.

    The texts are not read here (``context_pack_bodies`` reads the bodies of
    the lines a pack may keep); without *ai* the pack stays at level 0
    whatever the instance has.
    """
    window = window or TimeWindow()
    model_id = await level_of(session, window) if ai else None
    hood = await gather(session, user, root, window=window, suggestions=model_id is not None)
    project = await _project_of(session, hood)
    ctx = PackContext(
        session=session,
        user=user,
        root=root,
        hood=hood,
        project=project,
        window=window,
        now=window.as_of or now or datetime.now(UTC),
        level=1 if model_id is not None else 0,
        root_names=_names_of(hood),
    )
    ctx.texts = await load_texts(session, list(hood.candidates), bodies=False, as_of=window.as_of)
    if model_id is not None:
        ctx.centred = await _centred(session, model_id, root, hood)
    return ctx


async def build(
    session: AsyncSession,
    user: User,
    ref: str,
    *,
    budget_tokens: int = CONTEXT_PACK_DEFAULT_BUDGET,
    sections: Iterable[str] | None = None,
    window: TimeWindow | None = None,
    now: datetime | None = None,
) -> ContextPack:
    """The context pack of *ref* for *user*; see the module docstring.

    422 for a budget outside ``CONTEXT_PACK_MIN_BUDGET`` to ``CONTEXT_PACK_MAX_BUDGET``,
    an unknown section or a malformed ref; 404 for a ref the reader may not open.
    """
    budget_tokens = check_budget(budget_tokens)
    wanted = check_sections(sections)
    root = await resolve_pack_root(session, user, ref)
    ctx = await context_of(session, user, root, window=window, now=now)
    collected, gaps = await _collect(ctx, [SECTIONS[name] for name in wanted])
    ranked = [(section.name, section.share, items) for section, items in collected]
    read = await read_bodies(ctx, ranked, budget_tokens, max_items=CONTEXT_PACK_SECTION_MAX_ITEMS)
    allotments = allocate(
        [(name, share, lines.items) for (name, share, _items), lines in zip(ranked, read, strict=True)],
        budget_tokens,
        max_items=CONTEXT_PACK_SECTION_MAX_ITEMS,
    )
    packed = [
        PackSection(a.name, a.kept, a.omitted + lines.unread, a.tokens)
        for a, lines in zip(allotments, read, strict=True)
    ]
    _rank(item for section in packed for item in section.items)
    return ContextPack(
        root=root,
        subject=ctx.root_node,
        reader="anonymous" if user.is_anonymous else user.login,
        generated_at=datetime.now(UTC),
        window=ctx.window,
        budget_tokens=budget_tokens,
        ai_level=ctx.level,
        sections=packed,
        gaps=gaps,
        truncated=ctx.hood.truncated,
    )


async def ranked_neighbourhood(
    session: AsyncSession, user: User, root: NodeKey, *, limit: int, window: TimeWindow | None = None
) -> list[NodeKey]:
    """*root* and its *limit* best linked issues and pages for *user*: the neighbourhood ``who_knows`` ranks.

    Links only (no suggestions, no similarity) and no texts: the ranking, not the pack.
    """
    ctx = await context_of(session, user, root, window=window, ai=False)
    return neighbourhood_items(ctx, limit)


async def _collect(
    ctx: PackContext, sections: Sequence[Section]
) -> tuple[list[tuple[Section, list[PackItem]]], list[Gap]]:
    """The ranked items of each section that applies, and a gap for each one that is off."""
    from specivo.services.permission_service import is_module_enabled

    collected: list[tuple[Section, list[PackItem]]] = []
    gaps: list[Gap] = []
    for section in sections:
        applies = section.applies(ctx) if section.applies is not None else True
        if isinstance(applies, str):
            gaps.append(Gap(section.name, applies))
            continue
        if not applies:
            continue
        if section.module and not await is_module_enabled(ctx.session, ctx.project.id, section.module):
            gaps.append(Gap(section.name, GAP_MODULE_OFF, section.module))
            continue
        collected.append((section, await section.collect(ctx)))
    return collected, gaps


def _rank(items: Iterable[PackItem]) -> None:
    """Number the linked items of the whole pack by score (ties by ref); suggestions and people get no rank."""
    linked = sorted(
        (item for item in items if not item.suggested and item.type != "user"),
        key=lambda item: (-item.score, item.ref),
    )
    for position, item in enumerate(linked, start=1):
        item.rank = position


async def _project_of(session: AsyncSession, hood: Neighbourhood) -> Project:
    project = await session.scalar(select(Project).where(Project.key == hood.root.project))
    if project is None:  # the root was just resolved; only a concurrent delete gets here
        raise NotFoundError(f"{hood.root.ref} not found")
    return project


def _names_of(hood: Neighbourhood) -> list[str]:
    """How text names the root: its ref, and its title (a page's slug too)."""
    root = hood.root
    names = [root.ref, root.title]
    if root.type == WIKI_PAGE:
        names.append(root.ref.split("/", 1)[-1])
    return names


async def _centred(session: AsyncSession, model_id: int, root: NodeKey, hood: Neighbourhood) -> dict[NodeKey, float]:
    """The centred cosine to the root of every issue and page of the neighbourhood that has a vector.

    Centred on the mean of every vector of the root's project, items the reader
    may not see included (``vectors.centred_to_root``): accepted, as the mean is
    an aggregate of hundreds of items and moves a visible item's bonus only
    slightly; no item, text or count of a hidden one reaches the pack.
    """
    if root[0] not in (ISSUE, WIKI_PAGE):
        return {}
    from specivo.search.vectors import centred_to_root

    issues = sorted(int(key[1]) for key in hood.candidates if key[0] == ISSUE)
    pages = sorted(int(key[1]) for key in hood.candidates if key[0] == WIKI_PAGE)
    found = await centred_to_root(
        session, model_id, (root[0], int(root[1])), issue_ids=issues, page_ids=pages, min_items=SIMILAR_LINKS_MIN_ITEMS
    )
    return {(item_type, item_id): value for (item_type, item_id), value in found.items()}
