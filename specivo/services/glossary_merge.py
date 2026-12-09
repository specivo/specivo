"""Merging a concept into a curated one: its terms become aliases, its mentions move, and it is gone.

- The concept merged away may be curated or extracted; the one it goes into
  must be curated (422 ``glossary_not_curated``), not archived (422
  ``glossary_archived``) and another concept (422 ``glossary_merge_self``).
- Every term of the merged concept becomes an alias of the target (its name
  included). The target may then hold at most 50 terms, and the project at
  most 2,000 active terms (422 ``glossary_limit``); nothing changes then.
- Mentions move to the target. Where both had a mention of the same source,
  one row stays (one row per concept and source): a mention a person
  confirmed first, then one a person rejected, then a rule's, then the surer
  one (``glossary_mentions``).
- Both concepts are read again under the project's glossary lock, so a
  concurrent merge or archive is seen (404 for a concept merged away).
- Audited once, ``GLOSSARY_CONCEPT_MERGED`` on the merged concept, with
  ``into`` and how many terms and mentions moved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import update

from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptTerm, EntityConcept
from specivo.services import glossary_access
from specivo.services.glossary_mentions import move_mentions
from specivo.services.glossary_rematch import queue_rematch
from specivo.services.glossary_service import (
    CHANNEL_API,
    active_term_count,
    is_active,
    lock_project,
    log,
    reload,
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
    await lock_project(session, project.id)
    await reload(session, source)
    await reload(session, into)
    if into.curated_at is None:
        raise _refused(CODE_NOT_CURATED, "Merge into a curated concept; promote it first")
    if into.archived_at is not None:
        raise _refused(CODE_ARCHIVED, "Restore the concept before you merge into it")
    source_terms = await terms_of(session, source.id)
    target_count = len(await terms_of(session, into.id))
    check_concept_limit(target_count + len(source_terms))
    if not is_active(source):
        check_project_limit(await active_term_count(session, project.id), len(source_terms))
    moved = await move_mentions(session, source, into)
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
    queue_rematch(session, project.id)
    return into
