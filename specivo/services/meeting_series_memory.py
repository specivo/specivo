"""The speaker memory of meeting series: a label mapped by hand in one meeting is mapped at the next import.

Two hooks of the conversations speaker service
(``conversations.api.register_memory`` and
``register_mapping_listener``), registered on import from core's adapters
(``conversation_ports.install``):

- :func:`remember` is asked at every hand mapping (``SpeakerService.map``,
  a person or an agent) of a meeting's speaker, before the meeting's row
  lock. For a meeting of a series it locks the series first (the order
  ``materialise`` uses) and checks under that lock that the mapper (and an
  agent's person) may still open it. With both rows locked, it rechecks the
  meeting's visibility and the mapper's series access before it stores the
  normalised label with the person in ``meeting_series_speakers`` (one row
  per label and series, the last mapping
  wins), with the writer's provenance and the label as first heard
  (``display_label``: the form of the mapping that created the row, kept when
  a later mapping changes the person); a label mapped to nobody is
  forgotten. A mapper who lost the series still maps the speaker (the
  meeting is checked on its own) but the memory is left alone. Whether a
  guest the memory stops naming is pruned is read from the locked series too.
- :func:`recall` runs first at every automatic match: for a meeting of a
  series it names the remembered person of each pending label. The speaker
  service maps them as ``series`` only when they pass the same checks as
  every other step (a user the importer and an agent's person may list, a
  guest of the project they see), so the memory never names someone the
  importer could not have picked.

The series page, its REST routes and the MCP tool ``specivo_series_speakers``
list the memory (:func:`remembered`) to whoever opens the series and forget
one label (:func:`forget`), a write on the series: ``manage_meetings``, the
"on behalf of" guard and the series' row lock. Visibility and manage permission
are checked again under that lock. The write is audited as a series change (``speakers``).

Only core tables are read here (``meetings``, ``meeting_series_speakers``),
keyed by the conversation id the hooks are given: no statement joins the
``conv`` schema.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from specivo.conversations import api as conversations
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, VISIBILITY_PROJECT, ExternalParticipant, Meeting
from specivo.models.meeting_series import LABEL_MAX, MeetingSeries, MeetingSeriesSpeaker
from specivo.schemas.meeting import ParticipantUserOut
from specivo.schemas.meeting_series import SeriesSpeakerOut, SeriesSpeakersOut
from specivo.services.external_participant_service import ExternalParticipantService
from specivo.services.meeting_participants import people_out
from specivo.services.meeting_series_access import guard, is_visible, lock_if_opens, recheck_under_lock
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.provenance import stamp
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User


async def _series_of(session: AsyncSession, conversation: conversations.Conversation) -> int | None:
    if conversation.kind != conversations.KIND_MEETING:
        return None
    return await session.scalar(select(Meeting.series_id).where(Meeting.conversation_id == conversation.id))


async def _locked_series(
    session: AsyncSession, conversation: conversations.Conversation, actor: User
) -> MeetingSeries | None:
    """The meeting's series, locked, when the actor (and an agent's person) may open it; else None.

    A meeting never changes its series, so the id read before the meeting's
    lock is the series the mapping belongs to. The mapping rechecks manage
    permission under the meeting's lock while the series is still locked.
    """
    series_id = await _series_of(session, conversation)
    if series_id is None:
        return None
    series = await session.get(MeetingSeries, series_id)
    # Checked first without the lock, so a mapper who never opens the series does not hold it up.
    if series is None or not await is_visible(session, series, actor):
        return None
    if not await lock_if_opens(session, actor, series):
        return None
    return series


async def recall(
    session: AsyncSession, conversation: conversations.Conversation, pending: Sequence[Any]
) -> dict[int, conversations.PersonKey]:
    """The remembered person of each of *pending* (speakers: ``id``, ``label_normalized``) in the meeting's series."""
    series_id = await _series_of(session, conversation)
    if series_id is None or not pending:
        return {}
    labels = {speaker.label_normalized for speaker in pending}
    rows = await session.execute(
        select(
            MeetingSeriesSpeaker.label_normalized,
            MeetingSeriesSpeaker.user_id,
            MeetingSeriesSpeaker.external_participant_id,
        ).where(MeetingSeriesSpeaker.series_id == series_id, MeetingSeriesSpeaker.label_normalized.in_(labels))
    )
    known: dict[str, conversations.PersonKey] = {
        label: ("user", user_id) if user_id is not None else ("external", int(external_id or 0))
        for label, user_id, external_id in rows.all()
    }
    return {speaker.id: known[speaker.label_normalized] for speaker in pending if speaker.label_normalized in known}


async def _meeting_accepts_memory(session: AsyncSession, conversation_id: int) -> bool:
    visibility = await session.scalar(select(Meeting.visibility).where(Meeting.conversation_id == conversation_id))
    return visibility == VISIBILITY_PROJECT


async def remember(
    session: AsyncSession, conversation: conversations.Conversation, actor: User
) -> conversations.OnMapped | None:
    """Before a hand mapping takes the meeting's lock: lock the meeting's series; what to keep once it is saved.

    Only for a series the actor may open under that lock: someone mapping a
    speaker in a meeting of a series hidden from them (or lost meanwhile)
    must not change what that series remembers (None: nothing is written). A meeting restricted to its
    participants leaves no memory at all: the series' readers are not its readers.
    """
    # A restricted meeting's speaker labels (and the people they map to) must not reach the readers of its series.
    if not await _meeting_accepts_memory(session, conversation.id):
        return None
    series = await _locked_series(session, conversation, actor)
    if series is None:
        return None

    async def keep(speaker: Any, key: conversations.PersonKey | None) -> None:
        # The meeting lock may have waited for a restriction. The mapping's check also refreshed the actor and roles.
        if not await _meeting_accepts_memory(session, conversation.id) or not await is_visible(session, series, actor):
            return
        await _keep(session, series, _Label(speaker.label_normalized, speaker.label), key, actor)

    return keep


@dataclass(frozen=True, slots=True)
class _Label:
    """A speaker label: the key every match uses, and the form it was heard in."""

    normalized: str
    heard: str


async def _keep(
    session: AsyncSession,
    series: MeetingSeries,
    label: _Label,
    key: conversations.PersonKey | None,
    actor: User,
) -> None:
    """Keep (or, for nobody, forget) the person a hand mapping gave *label* in the locked *series*.

    A new row keeps the label as heard; an existing one keeps the form it was first heard in.
    A guest a restricted series no longer names is pruned like a participant
    (``ExternalParticipantService.prune_orphans``).
    """
    where = (MeetingSeriesSpeaker.series_id == series.id, MeetingSeriesSpeaker.label_normalized == label.normalized)
    before = await session.scalar(select(MeetingSeriesSpeaker.external_participant_id).where(*where))
    if key is None:
        await session.execute(delete(MeetingSeriesSpeaker).where(*where))
    else:
        person = {
            "user_id": key[1] if key[0] == "user" else None,
            "external_participant_id": key[1] if key[0] == "external" else None,
        }
        provenance = stamp(actor).columns()
        stmt = insert(MeetingSeriesSpeaker).values(
            series_id=series.id,
            label_normalized=label.normalized,
            display_label=label.heard[:LABEL_MAX] or label.normalized,
            **person,
            **provenance,
        )
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="uq_meeting_series_speakers_series_label",
                set_={**person, **provenance, "updated_at": func.now()},
            )
        )
    if before is not None and series.visibility == VISIBILITY_PARTICIPANTS and key != ("external", before):
        await ExternalParticipantService().prune_orphans(session, series.project_id, [before])


@dataclass(frozen=True, slots=True)
class Remembered:
    """One remembered speaker label (as first heard) and the person it maps to, as a reader sees them.

    *user* is set for a user (named, or "Someone" without an id or login), else the guest is named in *person*.
    """

    id: int
    label: str
    person: str
    guest: bool
    user: ParticipantUserOut | None = None


async def remembered(session: AsyncSession, series: MeetingSeries, reader: User) -> list[Remembered]:
    """The labels *series* remembers, by label; the caller checked that *reader* may open the series.

    A user the reader may not list is "Someone" (``meeting_participants.people_out``).
    """
    rows = (
        await session.execute(
            select(MeetingSeriesSpeaker, ExternalParticipant.name)
            .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingSeriesSpeaker.external_participant_id)
            .where(MeetingSeriesSpeaker.series_id == series.id)
            .order_by(MeetingSeriesSpeaker.label_normalized, MeetingSeriesSpeaker.id)
        )
    ).all()
    people = await people_out(session, reader, {row.user_id for row, _name in rows if row.user_id is not None})
    out = []
    for row, guest_name in rows:
        if row.user_id is not None:
            user = people[row.user_id]
            out.append(Remembered(row.id, row.display_label, user.name, guest=False, user=user))
        else:
            out.append(Remembered(row.id, row.display_label, guest_name or _("Someone"), guest=True))
    return out


async def speakers_out(session: AsyncSession, series: MeetingSeries, reader: User) -> SeriesSpeakersOut:
    """:func:`remembered` as the REST and MCP response; the caller checked that *reader* may open the series."""
    items = [
        SeriesSpeakerOut(id=r.id, label=r.label, guest=r.guest, person=r.person, user=r.user)
        for r in await remembered(session, series, reader)
    ]
    return SeriesSpeakersOut(series_id=series.id, items=items)


async def forget(session: AsyncSession, series: MeetingSeries, memory_id: int, actor: User) -> None:
    """Forget one remembered label of *series*: the next import no longer maps it by itself.

    Under the series lock, recheck visibility and manage permission. A hidden series
    or an unknown label gives 404. Losing only manage permission gives 403.
    """
    await guard(session, actor, Permission.MANAGE_MEETINGS, series.project_id, series=series)
    await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, series)
    label = await session.scalar(
        select(MeetingSeriesSpeaker.label_normalized).where(
            MeetingSeriesSpeaker.id == memory_id, MeetingSeriesSpeaker.series_id == series.id
        )
    )
    if label is None:
        raise NotFoundError(_("Remembered speaker not found"))
    await _keep(session, series, _Label(label, label), None, actor)
    await SecurityAuditService().log_event(
        session,
        AuditEvent.MEETING_SERIES_UPDATED,
        user_id=actor.id,
        resource_type="meeting_series",
        resource_id=series.id,
        project_id=series.project_id,
        details={
            "series_id": series.id,
            "visibility": series.visibility,
            "changed": ["speakers"],
            **principal_details(actor),
        },
    )


def install() -> None:
    """Register both hooks with the conversations speaker service (idempotent); called on import."""
    conversations.register_memory(recall)
    conversations.register_mapping_listener(remember)


install()
