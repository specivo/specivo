"""Context pack API: what to read before working on an issue, a wiki page or a decision (``services.context_pack``)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from specivo.api.time_window import TIME_WINDOW
from specivo.core.constants import CONTEXT_PACK_DEFAULT_BUDGET
from specivo.core.database import ReadDbSession
from specivo.core.security import get_current_user
from specivo.core.time_window import TimeWindow
from specivo.models.user import User
from specivo.schemas.context_pack import ContextPackOut
from specivo.services.context_pack import build

router = APIRouter(tags=["links"])


@router.get("/context-pack/", response_model=ContextPackOut)
async def get_context_pack(
    ref: str = Query(..., max_length=512, description="An issue (ACME-12), wiki page (wiki:ACME/slug) or decision"),
    budget_tokens: int = Query(
        CONTEXT_PACK_DEFAULT_BUDGET, description="Tokens the items may cost at most (500 to 20000; chars/4)"
    ),
    sections: str | None = Query(
        None,
        max_length=200,
        description="Comma-separated sections: specs, decisions, issues, passages, glossary, people, suggested",
    ),
    window: TimeWindow = TIME_WINDOW,
    current_user: User = Depends(get_current_user),
    *,
    db: ReadDbSession,
) -> ContextPackOut:
    """What to read before working on an item, most useful first, cut to a token budget.

    Sections ``specs`` (wiki pages), ``decisions``, ``issues``, ``passages`` (quotes of the meetings that
    discussed the item, for meetings you may open), ``glossary`` (concepts the item mentions), ``people`` and,
    with a default embedding model, ``suggested`` (similar items, not linked). Each item says why it is there
    (``why``), its provenance, an excerpt and what it costs (``tokens``); ``omitted`` counts what the budget
    left out per section. Only what you may see is used, in any section, excerpt or count. 404 for a ref you
    may not open, exactly like a missing one; 422 for a budget outside 500 to 20,000, an unknown section or a
    malformed ref.
    ``as_of`` reads the graph as it was then (no suggestions); ``since`` / ``until`` keep the links made
    in that period.
    """
    names = sections.split(",") if sections is not None else None
    pack = await build(db, current_user, ref, budget_tokens=budget_tokens, sections=names, window=window)
    return ContextPackOut.model_validate(pack.as_dict())
