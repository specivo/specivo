"""The speaker memory of meeting series: a label mapped by hand in one meeting is mapped at the next import.

Two hooks of the conversations speaker service
(``conversations.api.register_series_memory`` and
``register_mapping_listener``), registered on import from core's adapters
(``conversation_ports.install``):

- :func:`remember` runs after every hand mapping (``SpeakerService.map``,
  a person or an agent) of a meeting's speaker. For a meeting of a series the
  mapper may open it
  stores the normalised label with the person in ``meeting_series_speakers``
  (one row per label and series, the last mapping wins), with the writer's
  provenance; a label mapped to nobody is forgotten.
- :func:`recall` runs first at every automatic match: for a meeting of a
  series it names the remembered person of each pending label. The speaker
  service maps them as ``series`` only when they pass the same checks as
  every other step (a user the importer and an agent's person may list, a
  guest of the project they see), so the memory never names someone the
  importer could not have picked.

Only core tables are read here (``meetings``, ``meeting_series_speakers``),
keyed by the conversation id the hooks are given: no statement joins the
``conv`` schema.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from specivo.conversations import api as conversations
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, Meeting
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesSpeaker
from specivo.services.external_participant_service import ExternalParticipantService
from specivo.services.meeting_series_access import is_visible
from specivo.services.provenance import stamp

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User


async def _series_of(session: AsyncSession, conversation: conversations.Conversation) -> int | None:
    if conversation.kind != conversations.KIND_MEETING:
        return None
    return await session.scalar(select(Meeting.series_id).where(Meeting.conversation_id == conversation.id))


async def _writable_series(
    session: AsyncSession, conversation: conversations.Conversation, actor: User
) -> MeetingSeries | None:
    """The meeting's series, when the actor (and an agent's person) may open it; else None (nothing is written)."""
    series_id = await _series_of(session, conversation)
    if series_id is None:
        return None
    series = await session.get(MeetingSeries, series_id)
    if series is None or not await is_visible(session, series, actor):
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


async def remember(
    session: AsyncSession,
    conversation: conversations.Conversation,
    label_normalized: str,
    key: conversations.PersonKey | None,
    actor: User,
) -> None:
    """Keep (or, for nobody, forget) the person a hand mapping gave *label_normalized* in the meeting's series.

    Only for a series the actor may open: someone mapping a speaker in a
    meeting of a series hidden from them must not change what that series
    remembers. A guest a restricted series no longer names is pruned like a
    participant (``ExternalParticipantService.prune_orphans``).
    """
    series = await _writable_series(session, conversation, actor)
    if series is None:
        return
    where = (MeetingSeriesSpeaker.series_id == series.id, MeetingSeriesSpeaker.label_normalized == label_normalized)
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
            series_id=series.id, label_normalized=label_normalized, **person, **provenance
        )
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="uq_meeting_series_speakers_series_label",
                set_={**person, **provenance, "updated_at": func.now()},
            )
        )
    if before is not None and series.visibility == VISIBILITY_PARTICIPANTS and key != ("external", before):
        await ExternalParticipantService().prune_orphans(session, series.project_id, [before])


def install() -> None:
    """Register both hooks with the conversations speaker service (idempotent); called on import."""
    conversations.register_series_memory(recall)
    conversations.register_mapping_listener(remember)


install()
