"""What a transcript change that would take held passage links away may tell, and when it is refused.

Held links (``passage_link_hooks.held_clause``: not rejected, not an
unconfirmed suggestion) block a passage delete and a replace import. Two
rules keep those refusals from saying or doing more than the actor's own
rights allow:

- **A delete refused because of links** names only the links whose targets
  the reader may see (``passage_link_reads.links_for_reader``). When a held
  link points at an item they may not see, the refusal says only that the
  passage is "linked to items you may not see": never which, nor how many.
  That much is unavoidable: the refusal itself is the reason the passage
  stays.
- **A forced replace** removes the held links with the passages. It is
  refused (403 ``transcript_links_not_removable``) when one of them points
  at an item the actor may not see or may not change, because removing that
  link by hand would be refused too (``meeting_link_service.authorize_target``:
  ``edit_issues`` or ``manage_wiki`` on the target, and an agent's person).
  The refusal names no item. Registered with the conversations package
  (``register_forced_clear_check``), so it runs under the import's locks,
  right before the links would go.
"""

from __future__ import annotations

import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.user import User
from specivo.services.entity_link_types import ISSUE
from specivo.services.meeting_access import guard
from specivo.services.meeting_link_service import target_of, target_project, visible_items
from specivo.services.passage_link_hooks import held_clause
from specivo.services.permission_service import Permission, check_module_permission

CODE_NOT_REMOVABLE = "transcript_links_not_removable"


async def _held_targets(
    session: AsyncSession, conversation_id: int, passage_id: uuid.UUID | None = None
) -> list[tuple[str, int]]:
    """The distinct targets of the held links of the conversation (of one passage, either end, when given)."""
    stmt = select(PassageLink.target_issue_id, PassageLink.target_wiki_page_id).where(
        PassageLink.conversation_id == conversation_id, held_clause()
    )
    if passage_id is not None:
        stmt = stmt.where(or_(PassageLink.passage_id == passage_id, PassageLink.end_passage_id == passage_id))
    rows = (await session.execute(stmt.distinct())).all()
    return sorted({target_of(row) for row in rows})


async def links_hidden_from(session: AsyncSession, reader: User, conversation_id: int, passage_id: uuid.UUID) -> bool:
    """Whether a held link of the passage (either end) points at an item *reader* may not see."""
    items = await _held_targets(session, conversation_id, passage_id)
    return bool(items) and len(await visible_items(session, reader, items)) < len(items)


def has_links_message(hidden: bool) -> str:
    """The delete refusal's text: with *hidden*, that some of the links point at items the reader may not see."""
    if hidden:
        return _(
            "The passage is linked, also to items you may not see; those links must be removed by someone "
            "who can see them before it can be deleted."
        )
    return _("The passage is linked; remove its links before deleting it.")


async def delete_refusal(session: AsyncSession, reader: User, meeting: Meeting, number: int) -> AppError:
    """The 409 ``passage_has_links`` of a refused delete of passage *number*, worded for *reader*."""
    passage = await conversations.passage_by_number(
        session, meeting.conversation_id, conversations.KIND_MEETING, number
    )
    hidden = passage is not None and await links_hidden_from(session, reader, meeting.conversation_id, passage.id)
    return AppError(code=conversations.PASSAGE_HAS_LINKS, message=has_links_message(hidden), status_code=409)


def _not_removable() -> AppError:
    return AppError(
        code=CODE_NOT_REMOVABLE,
        message=_(
            "Passages of this transcript are linked to items you may not change; the replace would remove "
            "those links. Ask someone who may change them to remove the links first."
        ),
        status_code=403,
    )


async def refuse_forced_clear(session: AsyncSession, conversation_id: int, actor: User) -> None:
    """403 unless *actor* could remove every held link of the conversation by hand; see the module."""
    items = await _held_targets(session, conversation_id)
    if not items:
        return
    visible = await visible_items(session, actor, items)
    if len(visible) < len(items):
        raise _not_removable()
    for kind, target_id in items:
        project_id = await target_project(session, kind, target_id)
        permission = Permission.EDIT_ISSUES if kind == ISSUE else Permission.MANAGE_WIKI
        if not await check_module_permission(session, actor, project_id, permission):
            raise _not_removable()
        # An agent's person must be allowed to change the target too, as for an unlink by hand.
        await guard(session, actor, permission, project_id, items=[(kind, target_id)])
