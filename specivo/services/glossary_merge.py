"""Merging a concept into a curated one: its terms become aliases, its mentions move, and it is gone.

- The concept merged away may be curated or extracted; the one it goes into
  must be curated (422 ``glossary_not_curated``), not archived (422
  ``glossary_archived``) and another concept (422 ``glossary_merge_self``).
- Every term of the merged concept becomes an alias of the target (its name
  included). The target may then hold at most 50 terms, and the project at
  most 2,000 active terms (422 ``glossary_limit``); nothing changes then.
- Mentions move to the target. Where both had a mention of the same source,
  one row stays (one row per concept and source): a mention a person
  reviewed (confirmed or rejected) first, then a rule's, then the surer one.
- Audited once, ``GLOSSARY_CONCEPT_MERGED`` on the merged concept, with
  ``into`` and how many terms and mentions moved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import delete, select, update

from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.provenance import ORIGIN_RULE
from specivo.services import glossary_access
from specivo.services.glossary_service import (
    CHANNEL_API,
    active_term_count,
    is_active,
    lock_project,
    log,
    terms_of,
)
from specivo.services.glossary_terms import (
    CODE_ARCHIVED,
    CODE_MERGE_SELF,
    CODE_NOT_CURATED,
    check_concept_limit,
    check_project_limit,
)
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


def _refused(code: str, message: str) -> AppError:
    return AppError(code=code, message=message, status_code=422, field="into")


def mention_rank(mention: ConceptMention) -> tuple[bool, bool, float, int]:
    """Which of two mentions of one source a merge keeps: the higher rank."""
    reviewed = mention.confirmed_at is not None or mention.rejected_at is not None
    return reviewed, mention.origin == ORIGIN_RULE, mention.confidence, -mention.id


async def _move_mentions(session: AsyncSession, source: EntityConcept, target: EntityConcept) -> int:
    """Move *source*'s mentions to *target*, one row per source item; how many of *source*'s rows were kept."""
    rows = await session.execute(select(ConceptMention).where(ConceptMention.concept_id.in_([source.id, target.id])))
    by_item: dict[tuple[str, int], list[ConceptMention]] = {}
    for mention in rows.scalars():
        by_item.setdefault(mention.source, []).append(mention)
    losers: list[int] = []
    moved: list[int] = []
    for mentions in by_item.values():
        keep = max(mentions, key=mention_rank)
        losers += [m.id for m in mentions if m is not keep]
        if keep.concept_id == source.id:
            moved.append(keep.id)
    if losers:
        await session.execute(delete(ConceptMention).where(ConceptMention.id.in_(losers)))
    if moved:
        await session.execute(update(ConceptMention).where(ConceptMention.id.in_(moved)).values(concept_id=target.id))
    return len(moved)


async def merge(
    session: AsyncSession,
    project: Project,
    source: EntityConcept,
    into: EntityConcept,
    actor: User,
    *,
    channel: str = CHANNEL_API,
) -> EntityConcept:
    """Merge *source* into the curated concept *into*; see the module docstring. Returns *into*."""
    await glossary_access.require_manage(session, actor, project)
    if source.id == into.id:
        raise _refused(CODE_MERGE_SELF, "A concept cannot be merged into itself")
    if into.curated_at is None:
        raise _refused(CODE_NOT_CURATED, "Merge into a curated concept; promote it first")
    if into.archived_at is not None:
        raise _refused(CODE_ARCHIVED, "Restore the concept before you merge into it")
    await lock_project(session, project.id)
    source_terms = await terms_of(session, source.id)
    target_count = len(await terms_of(session, into.id))
    check_concept_limit(target_count + len(source_terms))
    if not is_active(source):
        check_project_limit(await active_term_count(session, project.id), len(source_terms))
    moved = await _move_mentions(session, source, into)
    await session.execute(
        update(ConceptTerm).where(ConceptTerm.concept_id == source.id).values(concept_id=into.id, is_primary=False)
    )
    await log(
        session,
        AuditEvent.GLOSSARY_CONCEPT_MERGED,
        source,
        actor,
        channel,
        into=into.id,
        terms=len(source_terms),
        mentions=moved,
    )
    await session.delete(source)
    into.updated_at = utcnow()
    await session.flush()
    return into
