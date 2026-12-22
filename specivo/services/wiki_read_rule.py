"""Who may read a wiki and the files on it: one rule for downloads, the link graph and the ref check.

- :func:`readable_wiki_projects`: the projects whose wiki a reader may read
  (``view_wiki`` with the wiki module on, which binds administrators too), at
  a cost that does not depend on the ids asked about.
- A **wiki file** is a file on a wiki page or on a comment of a wiki page. It
  is readable only while its page is live (not in the trash) and the page's
  wiki is readable; a wiki comment's file is in addition for administrators
  only (who reach the project with the key they use), as it always was.
  :func:`readable_wiki_files` decides it for rows a caller already loaded
  (the ref check reads them in its own statement, joined with
  :func:`join_live_page` and :func:`wiki_on_column`);
  :func:`readable_wiki_containers` loads them for containers
  (``AttachmentService.can_view_container``, ``AttachmentType.load_visible``).

The anonymous reader gets no file from any caller; that check stays with the
callers, which leave attachments out of every anonymous answer.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import and_, false, func, literal, or_, select, true, union_all

from specivo.core.sql_ids import id_in
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule, Project
from specivo.models.wiki import Wiki, WikiPage

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: ``Attachment.container_type`` of a file on a wiki page, and of a file on a comment (an issue's or a page's).
PAGE_CONTAINER = "WikiPage"
COMMENT_CONTAINER = "Journal"


async def readable_wiki_projects(session: AsyncSession, reader: User, project_ids: set[int]) -> set[int]:
    """Which of *project_ids* have a wiki *reader* may read (``view_wiki``, module on), at a cost that hides them.

    A non-administrator is checked over its own and the public projects, not
    over *project_ids*, so a hidden project's id costs what an unknown one
    does. An administrator reaches every project anyway (within the key's
    limit, which ``projects_granting`` applies). Also the check behind
    ``[[KEY:Page]]`` links (``wiki_link_keys``).
    """
    from specivo.services.api_key_scope import acts_as_admin
    from specivo.services.permission_service import Permission, projects_granting, user_memberships

    if acts_as_admin(reader):
        candidates = select(Project).where(id_in(Project.id, project_ids))
    else:
        member_ids = set(await user_memberships(session, reader))
        candidates = select(Project).where(or_(id_in(Project.id, member_ids), Project.is_public.is_(True)))
    projects = list((await session.execute(candidates)).scalars())
    return await projects_granting(session, reader, projects, Permission.VIEW_WIKI, module=True) & project_ids


def wiki_on_column() -> ColumnElement[bool]:
    """Whether the wiki module is on in ``Wiki.project_id`` (false when no wiki row joined)."""
    on = Wiki.project_id.in_(select(EnabledModule.project_id).where(EnabledModule.name == "wiki"))
    return func.coalesce(on, false())


def join_live_page(stmt: Select[Any], page_id: ColumnElement[Any]) -> Select[Any]:
    """Outer-join the live page *page_id* names and its wiki: ``Wiki.project_id`` is NULL for a trashed page."""
    return stmt.outerjoin(WikiPage, and_(WikiPage.id == page_id, WikiPage.deleted_at.is_(None))).outerjoin(
        Wiki, Wiki.id == WikiPage.wiki_id
    )


@dataclass(frozen=True, slots=True)
class WikiFile:
    """A file's place in a wiki: *project_id* of the live page's wiki (None when the page is gone)."""

    key: Hashable
    project_id: int | None
    wiki_on: bool
    on_comment: bool


async def readable_wiki_files(session: AsyncSession, reader: User, files: Iterable[WikiFile]) -> set[Hashable]:
    """The keys of *files* *reader* may open (module docstring).

    An administrator is decided from the rows (module on, the key reaches the
    project); anyone else by :func:`readable_wiki_projects`, whose cost does
    not depend on the files, so a file on a hidden page costs what a missing
    one does.
    """
    from specivo.services.api_key_scope import acts_as_admin, admin_reaches

    files = list(files)
    admin = acts_as_admin(reader)
    wikis = (
        set()
        if admin
        else await readable_wiki_projects(session, reader, {f.project_id for f in files if f.project_id is not None})
    )

    def readable(f: WikiFile) -> bool:
        if f.project_id is None:
            return False
        wiki = (f.wiki_on and admin_reaches(reader, f.project_id)) if admin else f.project_id in wikis
        return wiki and (not f.on_comment or admin_reaches(reader, f.project_id))

    return {f.key for f in files if readable(f)}


async def readable_wiki_containers(
    session: AsyncSession, reader: User, containers: Iterable[tuple[str, int]]
) -> set[tuple[str, int]]:
    """Which of *containers* (``(container_type, container_id)``) hold wiki files *reader* may open.

    ``WikiPage`` containers and ``Journal`` containers that are comments of a
    wiki page are wiki containers; any other container is never in the answer
    (an issue's comment follows its issue, decided by the caller).
    """
    from specivo.services.api_key_scope import acts_as_admin

    admin = acts_as_admin(reader)
    containers = list(containers)
    page_ids = [cid for ctype, cid in containers if ctype == PAGE_CONTAINER]
    journal_ids = [cid for ctype, cid in containers if ctype == COMMENT_CONTAINER] if admin else []
    if not page_ids and not journal_ids:
        return set()
    # Live pages only: a file whose page is in the trash has no row, so it is not readable.
    live = and_(Wiki.id == WikiPage.wiki_id, WikiPage.deleted_at.is_(None))
    columns = (Wiki.project_id.label("project_id"), wiki_on_column().label("wiki_on"))
    pages = (
        select(literal(PAGE_CONTAINER).label("ctype"), WikiPage.id.label("cid"), *columns, false().label("on_comment"))
        .join(Wiki, live)
        .where(id_in(WikiPage.id, page_ids))
    )
    comments = (
        select(literal(COMMENT_CONTAINER).label("ctype"), Journal.id.label("cid"), *columns, true().label("on_comment"))
        .join(WikiPage, WikiPage.id == Journal.wiki_page_id)
        .join(Wiki, live)
        .where(id_in(Journal.id, journal_ids))
    )
    rows = (await session.execute(union_all(pages, comments))).all()
    files = [WikiFile((r.ctype, r.cid), r.project_id, bool(r.wiki_on), bool(r.on_comment)) for r in rows]
    return cast("set[tuple[str, int]]", await readable_wiki_files(session, reader, files))


__all__ = [
    "COMMENT_CONTAINER",
    "PAGE_CONTAINER",
    "WikiFile",
    "join_live_page",
    "readable_wiki_containers",
    "readable_wiki_files",
    "readable_wiki_projects",
    "wiki_on_column",
]
