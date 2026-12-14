"""What a transcript change that would take held passage links away may tell, and when it is refused.

Held links (``passage_link_hooks.held_clause``: not rejected, not an
unconfirmed rule link) to live targets block a passage delete and a replace
import. A passage counts as linked when a part of a linked excerpt starts or
ends on it (a passage inside a range may go: the range closes up around it).
Two
rules keep those refusals from saying or doing more than the actor's own
rights allow, and a third keeps a link nobody can reach from blocking
anyone:

- **A delete refused because of links** names only the links whose targets
  the reader may see (``passage_link_reads.links_for_reader``). When a held
  link points at an item they may not see, the refusal says only that the
  passage is linked to items they may not see: never which, nor how many.
  That one bit is unavoidable: the refusal itself is why the passage stays.
- **A forced replace** removes the held links with the passages. It is
  refused (403 ``transcript_links_not_removable``) when one of them points
  at a live item the actor may not see or may not change, because removing
  that link by hand would be refused too (``meeting_link_service.authorize_target``:
  ``edit_issues`` or ``manage_wiki`` on the target, and an agent's person,
  whose refusal is audited as ``on_behalf_of_refused`` and answered with the
  same code). The refusal names no item. That a 403 instead of a 201 tells
  the importer that some hidden link exists in the transcript is accepted:
  the alternative is removing it silently. Registered with the
  conversations package (``register_forced_clear_check``), so it runs under
  the import's locks, right before the links would go.
- **A link to a dead target** (a wiki page in the trash, an item of a
  project whose module is off; :func:`live_held_targets`) blocks nothing:
  nobody can remove it (a link to an issue of a project with issue tracking
  off may still be listed), and it would otherwise block the passage delete
  and the replace for everyone. A passage delete
  (:func:`passage_has_live_links`, the ``has_links`` hook) and a replace
  import, plain (:func:`conversation_has_live_links`, the link check) or
  forced, go ahead and remove such links with the passages (the
  ``on_delete`` and ``on_clear`` hooks); the delete refusal does not count
  them among the items the reader may not see. A link to a live target the
  actor may not see still blocks all three. Each removal of such links
  (:func:`dead_held`) is audited, for administrators only
  (``passage_link_audit``).

Out of scope, on purpose: deleting a meeting or a project removes its links
whatever their targets (it needs ``delete_meetings`` or the project's
deletion), and links that are not held (rejected ones, unconfirmed rule
links) go with their passages without a check, as they block nothing.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import BigInteger, Select, and_, any_, bindparam, exists, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.project import EnabledModule
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.acting_principal import CODE_NOT_PERMITTED, OnBehalfOfError
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE
from specivo.services.meeting_access import guard
from specivo.services.meeting_link_service import target_of, visible_items
from specivo.services.passage_link_hooks import held_clause
from specivo.services.permission_service import Permission, check_module_permission

CODE_NOT_REMOVABLE = "transcript_links_not_removable"

#: The module an item's project must have on for the item to be live.
_MODULE = {ISSUE: "issue_tracking", WIKI_PAGE: "wiki"}


@dataclass(frozen=True, slots=True)
class Blockers:
    """What a reader may be told about the held links of a passage."""

    visible: bool
    hidden: bool


async def _ending_on(session: AsyncSession, passage_id: uuid.UUID) -> list[int]:
    """The excerpts with a part starting or ending on the passage."""
    return sorted(await conversations.excerpts_ending_on(session, [passage_id]))


async def _held_targets(
    session: AsyncSession, conversation_id: int | None = None, excerpt_ids: Sequence[int] | None = None
) -> list[tuple[str, int]]:
    """The distinct targets of the held links of the conversation and/or of the excerpts, as given."""
    stmt = select(PassageLink.target_issue_id, PassageLink.target_wiki_page_id).where(held_clause())
    if conversation_id is not None:
        stmt = stmt.where(PassageLink.conversation_id == conversation_id)
    if excerpt_ids is not None:
        stmt = stmt.where(PassageLink.excerpt_id.in_(list(excerpt_ids)))
    rows = (await session.execute(stmt.distinct())).all()
    return sorted({target_of(row) for row in rows})


async def live_held_targets(
    session: AsyncSession, conversation_id: int | None = None, excerpt_ids: Sequence[int] | None = None
) -> dict[tuple[str, int], int]:
    """The live targets of the held links (as :func:`_held_targets` selects them) and their projects; see the module."""
    held = await _held_targets(session, conversation_id, excerpt_ids)
    return await _live_projects(session, held) if held else {}


def _live_held() -> ColumnElement[bool]:
    """Held links whose target is live (:func:`_live_issues`, :func:`_live_pages`): they block a delete, a replace.

    Each ``IN`` only over a target column that is set: over the empty one it
    is NULL, and the clause would be NULL instead of false for a dead target.
    """
    return and_(
        held_clause(),
        or_(
            and_(PassageLink.target_issue_id.is_not(None), PassageLink.target_issue_id.in_(_live_issues(Issue.id))),
            and_(
                PassageLink.target_wiki_page_id.is_not(None),
                PassageLink.target_wiki_page_id.in_(_live_pages(WikiPage.id)),
            ),
        ),
    )


def dead_held() -> ColumnElement[bool]:
    """Held links whose target is dead: the ones a delete or a replace removes that nobody could unlink.

    Not ``not_(_live_held())``, so neither clause leans on the other; both
    are true or false for every link, never NULL (``held_clause`` included).
    """
    return and_(
        held_clause(),
        or_(
            and_(PassageLink.target_issue_id.is_not(None), PassageLink.target_issue_id.not_in(_live_issues(Issue.id))),
            and_(
                PassageLink.target_wiki_page_id.is_not(None),
                PassageLink.target_wiki_page_id.not_in(_live_pages(WikiPage.id)),
            ),
        ),
    )


def _live_held_of(excerpt_ids: Sequence[int]) -> ColumnElement[bool]:
    """Held links of the excerpts whose target is live (an array parameter: one shape for any number of ids)."""
    ids = bindparam("excerpt_ids", list(excerpt_ids), type_=ARRAY(BigInteger), unique=True)
    return and_(PassageLink.excerpt_id == any_(ids), _live_held())


async def passage_has_live_links(session: AsyncSession, passage_id: uuid.UUID) -> bool:
    """Whether a part of an excerpt with a held link to a live target starts or ends on the passage.

    A delete is then refused. The same two statements whatever the links
    point at (the excerpts, then one over their links, run even for none), so
    the check's shape tells nothing of hidden or dead targets.
    """
    ids = await _ending_on(session, passage_id)
    return bool(await session.scalar(select(exists().where(_live_held_of(ids)))))


async def conversation_has_live_links(session: AsyncSession, conversation_id: int) -> bool:
    """Whether a passage of the conversation holds a link to a live target: a replace without ``force`` is refused.

    One statement whatever the links point at, as :func:`passage_has_live_links`.
    """
    live = and_(PassageLink.conversation_id == conversation_id, _live_held())
    return bool(await session.scalar(select(exists().where(live))))


async def live_held_link_ids(session: AsyncSession, passage_id: uuid.UUID) -> set[int]:
    """The ids of the held links to live targets whose excerpts start or end a part on the passage."""
    ids = await _ending_on(session, passage_id)
    if not ids:
        return set()
    return set(await session.scalars(select(PassageLink.id).where(_live_held_of(ids))))


async def blockers_for(session: AsyncSession, reader: User, conversation_id: int, passage_id: uuid.UUID) -> Blockers:
    """Whether the passage's held links (a part's either end) point at live items *reader* may see, and others."""
    items = list(await live_held_targets(session, conversation_id, await _ending_on(session, passage_id)))
    seen = await visible_items(session, reader, items) if items else set()
    return Blockers(visible=bool(seen), hidden=len(seen) < len(items))


def has_links_message(blockers: Blockers) -> str:
    """The delete refusal's text, worded by what the reader may see of the passage's links."""
    if blockers.hidden and blockers.visible:
        return _(
            "The passage is linked, also to items you may not see; remove the links you can, and ask someone "
            "who can see the others to remove those, before deleting it."
        )
    if blockers.hidden:
        return _(
            "The passage is linked to items you may not see; those links must be removed by someone who can "
            "see them before it can be deleted."
        )
    return _("The passage is linked; remove its links before deleting it.")


async def delete_refusal(session: AsyncSession, reader: User, meeting: Meeting, number: int) -> AppError:
    """The 409 ``passage_has_links`` of a refused delete of passage *number*, worded for *reader*."""
    passage = await conversations.passage_by_number(
        session, meeting.conversation_id, conversations.KIND_MEETING, number
    )
    blockers = (
        await blockers_for(session, reader, meeting.conversation_id, passage.id)
        if passage is not None
        else Blockers(visible=False, hidden=False)
    )
    return AppError(code=conversations.PASSAGE_HAS_LINKS, message=has_links_message(blockers), status_code=409)


def _not_removable() -> AppError:
    return AppError(
        code=CODE_NOT_REMOVABLE,
        message=_(
            "Passages of this transcript are linked to items you may not change; the replace would remove "
            "those links. Ask someone who may change them to remove the links first."
        ),
        status_code=403,
    )


def _live_issues(*columns: Any) -> Select[Any]:
    """*columns* of the live issues: their project has issue tracking on."""
    return select(*columns).join(
        EnabledModule, and_(EnabledModule.project_id == Issue.project_id, EnabledModule.name == _MODULE[ISSUE])
    )


def _live_pages(*columns: Any) -> Select[Any]:
    """*columns* of the live wiki pages: not in the trash, their project has the wiki on."""
    return (
        select(*columns)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .join(
            EnabledModule,
            and_(EnabledModule.project_id == Wiki.project_id, EnabledModule.name == _MODULE[WIKI_PAGE]),
        )
        .where(WikiPage.deleted_at.is_(None))
    )


async def _live_projects(session: AsyncSession, items: list[tuple[str, int]]) -> dict[tuple[str, int], int]:
    """The project of each live item among *items* (it exists, not in the trash, its module on); two statements."""
    out: dict[tuple[str, int], int] = {}
    issue_ids = [target_id for kind, target_id in items if kind == ISSUE]
    if issue_ids:
        rows = await session.execute(_live_issues(Issue.id, Issue.project_id).where(id_in(Issue.id, issue_ids)))
        out.update({(ISSUE, int(iid)): int(pid) for iid, pid in rows.all()})
    page_ids = [target_id for kind, target_id in items if kind == WIKI_PAGE]
    if page_ids:
        rows = await session.execute(_live_pages(WikiPage.id, Wiki.project_id).where(id_in(WikiPage.id, page_ids)))
        out.update({(WIKI_PAGE, int(pid_)): int(project) for pid_, project in rows.all()})
    return out


async def refuse_forced_clear(session: AsyncSession, conversation_id: int, actor: User) -> None:
    """403 unless *actor* could remove every held link to a live item of the conversation by hand; see the module."""
    await refuse_unless_removable(session, actor, _not_removable, conversation_id=conversation_id)


async def refuse_unless_removable(
    session: AsyncSession,
    actor: User,
    refusal: Callable[[], AppError],
    *,
    conversation_id: int | None = None,
    excerpt_ids: Sequence[int] | None = None,
) -> None:
    """Raise *refusal* unless *actor* could remove every held link to a live item (of the conversation, the excerpts).

    The targets' projects are read in two statements, and the permission and
    an agent's person are checked once per project and permission.
    """
    projects = await live_held_targets(session, conversation_id, excerpt_ids)
    if not projects:
        return
    if len(await visible_items(session, actor, list(projects))) < len(projects):
        raise refusal()
    by_project: dict[tuple[int, Permission], list[tuple[str, int]]] = defaultdict(list)
    for item, project_id in projects.items():
        permission = Permission.EDIT_ISSUES if item[0] == ISSUE else Permission.MANAGE_WIKI
        by_project[(project_id, permission)].append(item)
    for (project_id, permission), items in sorted(by_project.items()):
        if not await check_module_permission(session, actor, project_id, permission):
            raise refusal()
        try:
            # An agent's person must be allowed to change the targets too, as for an unlink by hand (audited).
            await guard(session, actor, permission, project_id, items=items)
        except OnBehalfOfError as exc:
            if exc.code != CODE_NOT_PERMITTED:
                raise
            raise refusal() from None
