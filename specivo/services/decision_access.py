"""Who may read and write a project's decisions.

- **Read**: anyone who may view the project's issues (``view_issues``,
  issue tracking on) or read its wiki (``view_wiki``, wiki on). A project the
  caller cannot reach, one where they may do neither, and a key that names
  no project answer the same 404, built from the key as the caller wrote it
  (:func:`project_for_reader`), so neither the project nor its decision
  numbers can be probed. An agent working for a person needs the same read
  permission for both accounts, as with other project reads.
- **Write** (record, edit, supersede, delete, link): ``manage_decisions``
  (issue tracking on), 403 without it once the project is readable
  (:func:`require_manage`). An agent acting for a person also passes
  ``acting_principal.require``: the agent **and** the person need the
  permission and must see every item the write names (403
  ``on_behalf_of_not_permitted``, audited without naming an item).
- **Set-based** (:func:`readable_project_ids`): the projects of a batch whose
  decisions a reader may read, for listings across projects (the item type
  of the link graph, the citation check).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.journal import Journal
from specivo.models.wiki import WikiPage
from specivo.services import acting_principal
from specivo.services.decision_items import Source, describe, stored_source
from specivo.services.permission_service import Permission, check_module_permission, projects_granting
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.decision import Decision
    from specivo.models.project import Project
    from specivo.models.user import User

#: The permissions that let someone read a project's decisions (either one, with its module on).
READ_PERMISSIONS: tuple[Permission, ...] = (Permission.VIEW_ISSUES, Permission.VIEW_WIKI)


def project_not_found(key: str) -> NotFoundError:
    """The one 404 of a project whose decisions the caller may not read, or that does not exist."""
    return NotFoundError(f"Project '{key}' not found")


def decision_not_found() -> NotFoundError:
    """The 404 of a decision number with no decision in a project the caller may read."""
    return NotFoundError(_("Decision not found"))


async def can_read(session: AsyncSession, reader: User, project_id: int) -> bool:
    """Whether *reader* may read the decisions of project *project_id* (see the module docstring)."""
    for permission in READ_PERMISSIONS:
        if await check_module_permission(session, reader, project_id, permission):
            return True
    return False


async def readable_project_ids(session: AsyncSession, reader: User, projects: Iterable[Project]) -> set[int]:
    """The ids of *projects* whose decisions *reader* may read, in two membership queries."""
    projects = list(projects)
    if not projects:
        return set()
    readable: set[int] = set()
    for permission in READ_PERMISSIONS:
        readable |= await projects_granting(session, reader, projects, permission, module=True)
    return readable


async def candidate_projects(session: AsyncSession, reader: User) -> list[Project]:
    """The projects *reader* could read anything in: all of them for an administrator, else theirs and the public ones.

    Read without naming any project, so what it costs never tells a hidden
    project from a missing one; :func:`readable_project_ids` then decides.
    """
    from sqlalchemy import or_, select

    from specivo.models.project import Project
    from specivo.services.api_key_scope import acts_as_admin
    from specivo.services.permission_service import user_memberships

    candidates = select(Project)
    if not acts_as_admin(reader):
        member_ids = set(await user_memberships(session, reader))
        candidates = candidates.where(or_(id_in(Project.id, member_ids), Project.is_public.is_(True)))
    return list((await session.execute(candidates)).scalars())


async def readable_among(session: AsyncSession, reader: User, project_ids: set[int]) -> set[int]:
    """Which of *project_ids* have decisions *reader* may read, at a cost that does not tell hidden from missing.

    A non-administrator is checked over its own and the public projects, not
    over *project_ids* (as ``wiki_read_rule.readable_wiki_projects`` does), so a
    hidden project's id costs what an unknown one does.
    """
    from sqlalchemy import select

    from specivo.models.project import Project
    from specivo.services.api_key_scope import acts_as_admin

    if acts_as_admin(reader):
        projects = list((await session.execute(select(Project).where(id_in(Project.id, project_ids)))).scalars())
    else:
        projects = await candidate_projects(session, reader)
    return await readable_project_ids(session, reader, projects) & project_ids


async def project_for_reader(session: AsyncSession, reader: User, key: str) -> Project:
    """The project *key* names, if *reader* may read its decisions; else the one 404 of the module docstring.

    An anonymous visitor gets the uniform 401 of ``get_readable_by_key`` for a
    project they cannot reach, as on every other read.
    """
    wanted = (key or "").strip().upper()
    try:
        project = await ProjectService().get_readable_by_key(session, wanted, reader)
    except NotFoundError:
        raise project_not_found(wanted) from None
    await require_read(session, reader, project, wanted)
    return project


async def require_read(session: AsyncSession, reader: User, project: Project, key: str | None = None) -> None:
    """The 404 of the module docstring unless *reader* may read the decisions of *project*, already found.

    For a caller that has the project (a web page's ``ProjectForReader``): no
    second lookup by key. *key* is the key the 404 names (the project's own by
    default). An anonymous visitor gets the uniform 401 of ``get_readable_by_key``.
    """
    if await can_read(session, reader, project.id):
        return
    if reader.is_anonymous:
        raise AnonymousAccessDeniedError()
    raise project_not_found(key or project.key)


async def can_manage(session: AsyncSession, actor: User, project_id: int) -> bool:
    """Whether *actor* holds ``manage_decisions`` in project *project_id* (what the pages offer controls for)."""
    return await check_module_permission(session, actor, project_id, Permission.MANAGE_DECISIONS)


async def require_manage(
    session: AsyncSession, actor: User, project: Project, items: Iterable[acting_principal.Item] = ()
) -> None:
    """403 unless *actor* holds ``manage_decisions`` in *project*; then the "on behalf of" guard over *items*.

    The caller has found the project with :func:`project_for_reader`, so a
    project the actor cannot read never gets this far.
    """
    if not await check_module_permission(session, actor, project.id, Permission.MANAGE_DECISIONS):
        raise PermissionDeniedError(_("You do not have permission to manage decisions"))
    await acting_principal.require(session, actor, Permission.MANAGE_DECISIONS, project.id, list(items))


async def require_source_readable(session: AsyncSession, actor: User, decision: Decision) -> None:
    """403 on ``source`` when *actor* may neither replace nor clear the source of *decision* (:func:`source_locked`).

    The refusal never names or describes the source; the edit form already
    says that a hidden one exists.
    """
    if await source_locked(session, actor, decision):
        raise PermissionDeniedError(
            _("You cannot change or clear this decision's source, because you may not open it."), field="source"
        )


async def source_locked(session: AsyncSession, actor: User, decision: Decision) -> bool:
    """Whether *decision* has a live source that *actor*, or the person an agent acts for, may not open.

    A source that is gone for everyone (a wiki page in the trash, a comment on
    one, an excerpt whose meeting was deleted) does not lock: replacing it
    tells the writer nothing that a read does not already show. The edit form
    and ``DecisionService.update`` both ask this, so they always agree.
    """
    source = stored_source(decision)
    if not await _live(session, source):
        return False
    if await describe(session, actor, source) is None:
        return True
    binding = await acting_principal.read_binding(session, actor)
    if binding is None:
        return False
    return binding.person is None or await describe(session, binding.person, source) is None


async def _live(session: AsyncSession, source: Source) -> bool:
    """Whether *source* names something that still exists and is not in the trash."""
    if source.meeting_id is not None or source.issue_id is not None:
        return True
    page_id = source.wiki_page_id
    if source.journal_id is not None:
        journal = await session.get(Journal, source.journal_id)
        if journal is None or journal.wiki_page_id is None:
            return journal is not None
        page_id = journal.wiki_page_id
    if page_id is None:
        return False
    found = await session.execute(select(WikiPage.deleted_at).where(WikiPage.id == page_id))
    row = found.first()
    return row is not None and row[0] is None
