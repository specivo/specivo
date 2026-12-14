"""Moving mentions between concepts (a merge, or a curated concept taking over an extracted one).

One row stays per concept and source item: a mention a person confirmed
first, then one a person rejected (so a rejection is never lost to an
unreviewed guess), then a rule's, then the surer one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update

from specivo.core.sql_ids import id_in
from specivo.models.concept import ConceptMention
from specivo.models.provenance import ORIGIN_RULE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.concept import EntityConcept


def mention_rank(mention: ConceptMention) -> tuple[bool, bool, bool, float, int]:
    """Which of two mentions of one source item stays: the higher rank."""
    confirmed = mention.confirmed_at is not None
    reviewed = confirmed or mention.rejected_at is not None
    return confirmed, reviewed, mention.origin == ORIGIN_RULE, mention.confidence, -mention.id


async def move_mentions(session: AsyncSession, source: EntityConcept, target: EntityConcept) -> int:
    """Move *source*'s mentions to *target*, one row per source item; how many of *source*'s rows were kept."""
    rows = await session.execute(select(ConceptMention).where(ConceptMention.concept_id.in_([source.id, target.id])))
    by_item: dict[tuple[str, Any], list[ConceptMention]] = {}
    for mention in rows.scalars():
        by_item.setdefault(mention.source_key, []).append(mention)
    losers: list[int] = []
    moved: list[int] = []
    for mentions in by_item.values():
        keep = max(mentions, key=mention_rank)
        losers += [m.id for m in mentions if m is not keep]
        if keep.concept_id == source.id:
            moved.append(keep.id)
    if losers:
        await session.execute(delete(ConceptMention).where(id_in(ConceptMention.id, losers)))
    if moved:
        await session.execute(
            update(ConceptMention).where(id_in(ConceptMention.id, moved)).values(concept_id=target.id)
        )
    return len(moved)
