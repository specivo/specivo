"""Who may open a meeting series, and the access checks of its writes.

A series is read by the meetings rule (``meeting_visibility``, rules 1 to 5)
over its own columns: the ``meetings`` module on, ``view_meetings`` in the
project, within an API key's project limit; a series with ``visibility``
``participants`` only for its user participants and its author
(administrators always); an agent acting for a person only when that
person may open it too. Anyone else gets 404 for the series, its
occurrences and its agenda, and lists leave it out.

Writes need ``manage_meetings`` (deleting a series: ``delete_meetings``),
403 without it once the series is visible. An agent acting for a person is
bound by that person (:func:`guard`: ``acting_principal.require`` for the
project and the issues the write names, then the person must open the series
before and after the write); a series the person may not open is 404 for
the agent, and a write it tried is audited (``on_behalf_of_refused``,
:func:`get_for_reader` with ``audit_as``), as for meetings. Every write to
an existing series (its row, participants and topics, its delete and its
occurrences) rechecks visibility and write permission for the actor and
the person under the series' row lock (:func:`recheck_under_lock`). A speaker
mapping in a meeting of the series decides the series' speaker memory under
that lock too, taken before the meeting's (:func:`lock_if_opens`, from
``meeting_series_memory``): a mapper who lost the series writes nothing to it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import exists, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesParticipant
from specivo.services import acting_principal
from specivo.services.meeting_access import require_access, require_actor_write_permission
from specivo.services.meeting_visibility import ReadShape, own_rights_clause, visible_clause_for
from specivo.services.permission_service import Permission, check_permission, clear_role_cache

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


def _participant_clause(user_id: int) -> ColumnElement[bool]:
    # An alias, so the clause stays correlated to ``meeting_series`` inside queries over participants.
    mine = aliased(MeetingSeriesParticipant)
    return exists(select(mine.id).where(mine.series_id == MeetingSeries.id, mine.user_id == user_id))


SERIES = ReadShape(MeetingSeries.project_id, MeetingSeries.visibility, MeetingSeries.author_id, _participant_clause)


def series_not_found() -> NotFoundError:
    """The one 404 of a series the reader may not open (or that does not exist)."""
    return NotFoundError(_("Meeting series not found"))


async def visible_series_clause(session: AsyncSession, user: User) -> ColumnElement[bool]:
    """A predicate over ``meeting_series`` selecting every series *user* may open; see the module docstring."""
    return await visible_clause_for(session, user, SERIES)


async def is_visible(session: AsyncSession, series: MeetingSeries, user: User) -> bool:
    """Whether *user* (and, for an agent acting for a person, that person) may open *series*."""
    clause = await visible_series_clause(session, user)
    return await session.scalar(select(MeetingSeries.id).where(MeetingSeries.id == series.id, clause)) is not None


async def get_for_reader(
    session: AsyncSession,
    project: Project,
    series_id: int,
    reader: User,
    *,
    audit_as: Permission | None = None,
) -> MeetingSeries:
    """Series *series_id* of *project* if *reader* may open it; else 404, the same for a missing one.

    *audit_as* is the permission of a write: a 404 that only the person an
    agent acts for caused is then audited (:func:`audit_hidden_write`); the
    answer stays 404.
    """
    clause = await visible_series_clause(session, reader)
    series = await session.scalar(
        select(MeetingSeries).where(MeetingSeries.id == series_id, MeetingSeries.project_id == project.id, clause)
    )
    if series is None:
        if audit_as is not None:
            await audit_hidden_write(session, reader, audit_as, project.id, series_id)
        raise series_not_found()
    return series


async def open_series(
    session: AsyncSession,
    project: Project,
    series_id: int,
    user: User,
    permission: Permission = Permission.VIEW_MEETINGS,
    *,
    request: Request | None = None,
) -> MeetingSeries:
    """The series a route or tool addresses: meetings readable in *project* (404), the series open (404), *permission*.

    A write's 404 that only an agent's person caused is audited (:func:`get_for_reader` with ``audit_as``); a
    series the caller opens without *permission* is 403.
    """
    await require_access(session, user, project, request=request)
    reading = permission is Permission.VIEW_MEETINGS
    series = await get_for_reader(session, project, series_id, user, audit_as=None if reading else permission)
    if not reading:
        await require_access(session, user, project, permission, request=request)
    return series


async def lock_series(session: AsyncSession, series: MeetingSeries) -> None:
    """Take the series' row lock (writes and materialising queue on it); a series deleted meanwhile is 404.

    ``FOR NO KEY UPDATE``: it does not block the foreign key checks of rows
    that point at the series. Whoever holds a meeting of the series locked
    takes this lock before the meeting's (``materialise``, a speaker
    mapping), so no lock cycle forms. A delete takes the full lock itself.
    """
    try:
        await session.refresh(series, with_for_update={"key_share": True})
    except InvalidRequestError as exc:
        raise series_not_found() from exc


async def recheck_under_lock(session: AsyncSession, actor: User, permission: Permission, series: MeetingSeries) -> None:
    """Lock the series and recheck visibility and the requested permission from fresh roles.

    The series' twin of ``meeting_access.recheck_under_lock``: every write
    that acts on an existing series calls it right after :func:`guard`, so a
    restriction or participant change committed since the route found the
    series refuses the write with the route's own answer (404 "Meeting series
    not found"), audited as that 404 is when only an agent's person lost it.
    Losing only the write permission returns 403.
    """
    await lock_series(session, series)
    # Fresh roles and module answers: a role or the module taken away since the route's check refuses too.
    clear_role_cache(session)
    await _require_opens(session, actor, permission, series)
    await require_actor_write_permission(session, actor, series.project_id, permission)
    await acting_principal.require(session, actor, permission, series.project_id, (), check_actor=False)


async def lock_if_opens(session: AsyncSession, actor: User, series: MeetingSeries) -> bool:
    """Lock the series; whether the actor (and an agent's person) may open it now (False when it was deleted).

    For a write the series only follows from (a speaker mapping's memory):
    a series the actor lost is skipped, not refused, and nothing is audited,
    since the write the actor asked for goes on.
    """
    try:
        await lock_series(session, series)
    except NotFoundError:
        return False
    return await is_visible(session, series, actor)


async def _require_opens(session: AsyncSession, actor: User, permission: Permission, series: MeetingSeries) -> None:
    """404 (audited as the route's) unless *actor*, and an agent's person, may open *series* now."""
    if not await is_visible(session, series, actor):
        await audit_hidden_write(session, actor, permission, series.project_id, series.id)
        raise series_not_found()


async def guard(
    session: AsyncSession,
    actor: User,
    permission: Permission,
    project_id: int,
    *,
    series: MeetingSeries | None = None,
    items: Iterable[acting_principal.Item] = (),
) -> None:
    """The "on behalf of" guard of a series write; a no-op unless *actor* is an agent acting for someone else.

    With *series*, the agent and its person must still open it: 404 as from
    the route, audited the same way (:func:`recheck_under_lock` answers alike).
    """
    await acting_principal.require(session, actor, permission, project_id, list(items))
    principal = acting_principal.principal_for(actor.id)
    if series is not None and principal is not None and principal.acts_for_someone_else:
        await _require_opens(session, actor, permission, series)


async def person_sees(session: AsyncSession, actor: User, permission: Permission, series: MeetingSeries) -> None:
    """Refuse (403 ``on_behalf_of_not_permitted``, audited) unless the person an agent acts for opens *series*."""
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    from specivo.models.user import User as UserModel

    person = await session.get(UserModel, principal.on_behalf_of_id)
    if person is not None and await is_visible(session, series, person):
        return
    await acting_principal.audit_refusal(
        session, actor, principal, permission, series.project_id, acting_principal.CODE_NOT_PERMITTED
    )
    raise acting_principal.OnBehalfOfError(
        acting_principal.CODE_NOT_PERMITTED, _("The person this agent works for may not make this change.")
    )


async def audit_hidden_write(
    session: AsyncSession, actor: User, permission: Permission, project_id: int, series_id: int
) -> None:
    """Audit a write an agent tried on a series hidden from it only by the person it acts for.

    The same row and the same rules as ``meeting_access.audit_hidden_write``:
    both checks run for every agent acting for a person, and nothing is
    written when the agent could not make the write by its own rights.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    clause = await own_rights_clause(session, actor, SERIES)
    found = await session.scalar(
        select(MeetingSeries.id).where(MeetingSeries.id == series_id, MeetingSeries.project_id == project_id, clause)
    )
    permitted = await check_permission(actor, project_id, permission, session)
    if found is None or not permitted:
        return
    await acting_principal.audit_refusal(
        session, actor, principal, permission, project_id, acting_principal.CODE_NOT_PERMITTED
    )
