"""Excerpts of a meeting: list, read, make, change and delete them; resolve the selection a citing write names.

An excerpt is a citable selection of a meeting's passages, one or more parts
in time order (``conversations.api``, schema ``conv``). Passage links,
decision sources and action items point at one by id. The router has found
the meeting as every meetings route does (``meeting_lookup.find_meeting``:
404 for a meeting the caller may not open, which for an agent acting for a
person means both may), with ``view_meetings`` to read and
``manage_meetings`` to write (403).

- **Reads** need only to open the meeting: an excerpt shows the meeting's
  words and who made it, nothing of what points at it.
- **Writes** run the "on behalf of" guard for the meeting, take the
  meeting's row lock and check again under it (``recheck_under_lock``), then
  the transcript's lock, so they queue with transcript edits.
- **Changing the parts** of an excerpt changes every quote of it at once
  (the issues and pages it is linked to, the decision it is the source of).
  So it also needs what removing those links by hand needs: every held link
  of the excerpt to a live target points at an item the caller (and an
  agent's person) may see and change (``edit_issues``, ``manage_wiki``;
  403 ``excerpt_links_not_changeable`` otherwise, naming no item), and
  ``manage_decisions`` in the project of every decision it is the source of
  (403 likewise).
- **Delete** is refused with 409 ``excerpt_in_use`` while anything points at
  the excerpt (a link of any state, a decision, an action item); remove
  those first. The refusal names nothing.

:func:`resolve_selection` is what every citing write calls under those
locks: an ``excerpt_id`` of this meeting (404 for any other), or ``parts``,
from which an excerpt is made on the spot with the writer's provenance.
Every excerpt write stamps provenance (``provenance.stamp``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import CompoundSelect, select, union

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.models.decision import Decision
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.passage_link import PassageLink
from specivo.models.provenance import ORIGIN_RULE
from specivo.schemas.excerpt import ExcerptOut, parts_out
from specivo.services import meeting_participants
from specivo.services.acting_principal import OnBehalfOfError
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.permission_service import Permission, check_module_permission
from specivo.services.provenance import stamp

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User
    from specivo.schemas.excerpt import ExcerptCreate, ExcerptUpdate, SelectionIn

CODE_IN_USE = "excerpt_in_use"
CODE_NOT_CHANGEABLE = "excerpt_links_not_changeable"


def excerpt_not_found() -> NotFoundError:
    return NotFoundError(_("Excerpt not found"))


async def lock_transcript(session: AsyncSession, meeting: Meeting) -> None:
    """The conversation's row lock, after the meeting's: excerpt and link writes queue with edits and the rule."""
    await conversations.lock(session, await conversations.get(session, meeting.conversation_id))


async def excerpt_of(session: AsyncSession, meeting: Meeting, excerpt_id: int) -> conversations.ExcerptRef:
    """Excerpt *excerpt_id* of *meeting*; 404 for a missing one and one of another meeting alike."""
    found = (await conversations.excerpts_by_ids(session, [excerpt_id])).get(excerpt_id)
    if found is None or found.conversation_id != meeting.conversation_id:
        raise excerpt_not_found()
    return found


def _require_person_made(excerpt: conversations.ExcerptRef) -> conversations.ExcerptRef:
    """409 ``excerpt_made_by_rule`` for an excerpt the issue-key rule made and keeps on its key's words.

    The rule moves, rewrites and drops its excerpts as the text changes, so a
    person's parts, title or citation on one would be lost: cite the passage
    with parts instead.
    """
    if excerpt.origin == ORIGIN_RULE:
        raise AppError(
            code="excerpt_made_by_rule",
            message=_("This excerpt follows an issue key the rule found; select the passages with parts instead."),
            status_code=409,
        )
    return excerpt


async def visible_excerpt(
    session: AsyncSession, meeting: Meeting, excerpt_id: int, user: User
) -> conversations.ExcerptRef:
    """The meeting's excerpt *excerpt_id*, or 404 when it is missing or its every use is hidden from *user*.

    Every path that names an existing excerpt (read, cite, change, delete) goes
    through here, so a hidden excerpt answers exactly like a missing one.
    """
    from specivo.services.excerpt_visibility import hidden_excerpt_ids

    # The hidden set is read before the excerpt, so a hidden id and a missing one cost the same queries.
    hidden = await hidden_excerpt_ids(session, meeting, user)
    excerpt = await excerpt_of(session, meeting, excerpt_id)
    if excerpt.id in hidden:
        raise excerpt_not_found()
    return excerpt


async def resolve_selection(
    session: AsyncSession, meeting: Meeting, selection: SelectionIn, actor: User
) -> conversations.ExcerptRef:
    """The excerpt a citing write names; see the module docstring. The caller holds the transcript's lock.

    Citing an existing excerpt holds it (a held link or a decision makes its
    parts harder to change), so that takes ``manage_meetings``, as changing
    it does; one whose every use is hidden from *actor* is 404.
    """
    if selection.excerpt_id is not None:
        if not await check_module_permission(session, actor, meeting.project_id, Permission.MANAGE_MEETINGS):
            raise PermissionDeniedError(_("You do not have permission to cite an excerpt of this meeting"))
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        return _require_person_made(await visible_excerpt(session, meeting, selection.excerpt_id, actor))
    parts = selection.part_list() or []
    return await conversations.create_excerpt(
        session, meeting.conversation_id, conversations.KIND_MEETING, parts, stamp(actor).columns()
    )


async def referenced(session: AsyncSession, ids: Iterable[int]) -> set[int]:
    """Those of *ids* that a passage link (of any state), a decision or an action item points at."""
    wanted = sorted(set(ids))
    if not wanted:
        return set()
    stmt: CompoundSelect[Any] = union(
        select(PassageLink.excerpt_id).where(PassageLink.excerpt_id.in_(wanted)),
        select(Decision.source_excerpt_id).where(Decision.source_excerpt_id.in_(wanted)),
        select(MeetingActionItem.excerpt_id).where(MeetingActionItem.excerpt_id.in_(wanted)),
    )
    return {int(row) for row in (await session.execute(stmt)).scalars() if row is not None}


async def excerpts_out(
    session: AsyncSession, reader: User, project_id: int, refs: Sequence[conversations.ExcerptRef]
) -> list[ExcerptOut]:
    """*refs* as *reader* sees them, with actor names scoped to the meeting's project."""
    ids = {uid for ref in refs for uid in (ref.created_by_id, ref.created_on_behalf_of_id) if uid is not None}
    people = await meeting_participants.actors_out(session, reader, project_id, ids, allow_public=True)
    return [
        ExcerptOut(
            id=ref.id,
            title=ref.title,
            parts=parts_out(ref),
            origin=ref.origin,
            created_by=people.get(ref.created_by_id) if ref.created_by_id is not None else None,
            on_behalf_of=people.get(ref.created_on_behalf_of_id) if ref.created_on_behalf_of_id is not None else None,
            via_api_key=ref.created_via_api_key_id is not None,
            created_at=ref.created_at,
            updated_at=ref.updated_at,
        )
        for ref in refs
    ]


def _not_changeable() -> AppError:
    return AppError(
        code=CODE_NOT_CHANGEABLE,
        message=_(
            "The excerpt is quoted on items you may not change; changing its parts would change those quotes. "
            "Ask someone who may change them."
        ),
        status_code=403,
    )


async def require_quotes_changeable(session: AsyncSession, excerpt_id: int, actor: User) -> None:
    """403 unless *actor* may change every quote of the excerpt; see the module docstring."""
    from specivo.services.passage_link_guards import refuse_unless_removable

    await refuse_unless_removable(session, actor, _not_changeable, excerpt_ids=[excerpt_id])
    projects = set(
        (await session.execute(select(Decision.project_id).where(Decision.source_excerpt_id == excerpt_id))).scalars()
    )
    for project_id in sorted(projects):
        if not await check_module_permission(session, actor, project_id, Permission.MANAGE_DECISIONS):
            raise _not_changeable()
        try:
            await guard(session, actor, Permission.MANAGE_DECISIONS, project_id)
        except OnBehalfOfError:  # the same answer as for the actor's own rights: no project of a hidden decision
            raise _not_changeable() from None


class ExcerptService:
    """See the module docstring."""

    async def list(
        self, session: AsyncSession, meeting: Meeting, reader: User, *, offset: int = 0, limit: int = 50
    ) -> tuple[list[ExcerptOut], int]:
        """A page of the meeting's excerpts in the reading order of their first passages, and how many."""
        from specivo.services.excerpt_visibility import hidden_excerpt_ids

        refs, total = await conversations.excerpts_of_conversation(
            session,
            meeting.conversation_id,
            offset=offset,
            limit=limit,
            exclude=await hidden_excerpt_ids(session, meeting, reader),
        )
        return await excerpts_out(session, reader, meeting.project_id, refs), total

    async def get(self, session: AsyncSession, meeting: Meeting, excerpt_id: int, reader: User) -> ExcerptOut:
        """One excerpt; 404 when its every use is hidden from *reader* (``excerpt_visibility``)."""
        excerpt = await visible_excerpt(session, meeting, excerpt_id, reader)
        return (await excerpts_out(session, reader, meeting.project_id, [excerpt]))[0]

    async def _begin_write(self, session: AsyncSession, meeting: Meeting, actor: User) -> None:
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await lock_transcript(session, meeting)

    async def create(
        self, session: AsyncSession, meeting: Meeting, data: ExcerptCreate, actor: User
    ) -> conversations.ExcerptRef:
        """A new excerpt of the meeting (parts normalised, ``conversations.create_excerpt``)."""
        await self._begin_write(session, meeting, actor)
        return await conversations.create_excerpt(
            session,
            meeting.conversation_id,
            conversations.KIND_MEETING,
            data.part_list(),
            stamp(actor).columns(),
            title=data.title,
        )

    async def update(
        self, session: AsyncSession, meeting: Meeting, excerpt_id: int, data: ExcerptUpdate, actor: User
    ) -> conversations.ExcerptRef:
        """Change the title and/or replace the parts; see the module docstring."""
        await self._begin_write(session, meeting, actor)
        _require_person_made(await visible_excerpt(session, meeting, excerpt_id, actor))
        parts = data.part_list()
        if parts is not None:
            await require_quotes_changeable(session, excerpt_id, actor)
        return await conversations.update_excerpt(
            session,
            meeting.conversation_id,
            conversations.KIND_MEETING,
            excerpt_id,
            parts=parts,
            title=data.title,
            set_title="title" in data.model_fields_set,
        )

    async def delete(self, session: AsyncSession, meeting: Meeting, excerpt_id: int, actor: User) -> None:
        """Delete an excerpt nothing points at; 409 ``excerpt_in_use`` otherwise, 404 when hidden from *actor*."""
        await self._begin_write(session, meeting, actor)
        await visible_excerpt(session, meeting, excerpt_id, actor)
        if await referenced(session, [excerpt_id]):
            raise AppError(
                code=CODE_IN_USE,
                message=_("The excerpt is linked or cited; remove its links, decision source and action items first."),
                status_code=409,
            )
        await conversations.delete_excerpts(session, [excerpt_id])


async def drop_unreferenced_rule_excerpts(session: AsyncSession, ids: Iterable[int]) -> None:
    """Delete those of *ids* the issue-key rule made that nothing points at any more (its link went)."""
    wanted = set(ids)
    if not wanted:
        return
    left = wanted - await referenced(session, wanted)
    refs = await conversations.excerpts_by_ids(session, left)
    rule = [ref.id for ref in refs.values() if ref.origin == ORIGIN_RULE]
    await conversations.delete_excerpts(session, rule)
