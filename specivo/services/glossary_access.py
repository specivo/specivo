"""Who may read and write a project's glossary, and which of its concepts a reader sees.

- **Read**: the decision log's rule (``decision_access``): ``view_issues``
  (issue tracking on) or ``view_wiki`` (wiki on). A project the caller cannot
  reach, one where they may do neither, and a key that names no project
  answer the same 404.
- **Which concepts**: every curated concept (its name, aliases and
  description are authored content, not derived from a private source); an
  extracted one only while the project extracts concepts and only to a
  reader who may see a source that mentions it (:func:`visible_clause`). A
  concept the reader may not see is the same 404 as a missing one.
- **Write** (create, change, aliases, archive, restore, promote, merge):
  ``manage_glossary`` (wiki on), 403 without it once the project is readable
  (:func:`require_manage`). An agent acting for a person also passes
  ``acting_principal.require``: the agent **and** the person need the
  permission (403 ``on_behalf_of_not_permitted``, audited).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, or_

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.models.concept import EntityConcept
from specivo.services import acting_principal, agent_read_guard, decision_access
from specivo.services.permission_service import Permission, check_module_permission

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.services.entity_link_nodes import HubReader


def concept_not_found() -> NotFoundError:
    """The 404 of a concept id that is missing, of another project, or hidden from the reader."""
    return NotFoundError(_("Concept not found"))


async def project_for_reader(session: AsyncSession, reader: User, key: str) -> Project:
    """The project *key* names if *reader* may read its glossary; else the one 404 (see the module docstring)."""
    return await decision_access.project_for_reader(session, reader, key)


async def can_manage(session: AsyncSession, actor: User, project_id: int) -> bool:
    """Whether *actor* holds ``manage_glossary`` in project *project_id* (its wiki on)."""
    return await check_module_permission(session, actor, project_id, Permission.MANAGE_GLOSSARY)


async def require_manage(session: AsyncSession, actor: User, project: Project) -> None:
    """403 unless *actor* holds ``manage_glossary`` in *project*; then the "on behalf of" guard.

    The caller found the project with :func:`project_for_reader`, so a
    project the actor cannot read never gets this far.
    """
    if not await can_manage(session, actor, project.id):
        raise PermissionDeniedError(_("You do not have permission to manage the glossary"))
    await acting_principal.require(session, actor, Permission.MANAGE_GLOSSARY, project.id, [])


async def require_manage_read(session: AsyncSession, actor: User, project: Project) -> None:
    """:func:`require_manage` for a read gated on ``manage_glossary`` (a term's match count).

    An agent's person must hold it too, refused as a read (``agent_read_guard``).
    """
    if not await can_manage(session, actor, project.id):
        raise PermissionDeniedError(_("You do not have permission to manage the glossary"))
    await agent_read_guard.require(session, actor, Permission.MANAGE_GLOSSARY, project.id)


async def visible_clause(hubs: HubReader, project: Project) -> ColumnElement[bool]:
    """The concepts of *project* the reader of *hubs* may see (correlated on ``EntityConcept``)."""
    from specivo.services.concept_extraction import extraction_enabled
    from specivo.services.entity_link_concepts import seen_through_mention_clause

    curated = EntityConcept.curated_at.is_not(None)
    if not extraction_enabled(project.settings):
        return curated
    return or_(curated, and_(EntityConcept.archived_at.is_(None), await seen_through_mention_clause(hubs, project.id)))
