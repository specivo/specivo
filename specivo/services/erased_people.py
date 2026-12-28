"""An erased person as core knows them: external participants, and the names decisions give.

A participant no meeting, series or chat names any more is deleted. One that
is still listed keeps the row, since a meeting had that many people in it,
under the name "Erased person" and without e-mail, organisation and client.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection

from sqlalchemy import String, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in, values_in
from specivo.models.decision import Decision, DecisionDecider
from specivo.models.meeting import ExternalParticipant
from specivo.models.meeting_series import MeetingSeriesSpeaker
from specivo.services.external_participant_service import ExternalParticipantService, lock_guest_changes

_people = ExternalParticipantService()


async def forget(session: AsyncSession, participant_ids: Collection[int]) -> int:
    """Take the names and contact data of the participants out; how many there were."""
    rows = await session.execute(
        select(ExternalParticipant.project_id, ExternalParticipant.id).where(
            id_in(ExternalParticipant.id, participant_ids)
        )
    )
    by_project: dict[int, list[int]] = defaultdict(list)
    for project_id, participant_id in rows.tuples():
        by_project[project_id].append(participant_id)
    for project_id, ids in sorted(by_project.items()):
        await _forget_in(session, project_id, ids)
    return sum(map(len, by_project.values()))


async def _forget_in(session: AsyncSession, project_id: int, ids: Collection[int]) -> None:
    await lock_guest_changes(session, project_id)
    people = (
        await session.scalars(
            select(ExternalParticipant)
            .where(id_in(ExternalParticipant.id, ids))
            .order_by(ExternalParticipant.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    await _forget_deciders(session, project_id, {person.name for person in people})
    await session.execute(
        delete(MeetingSeriesSpeaker)
        .where(id_in(MeetingSeriesSpeaker.external_participant_id, ids))
        .execution_options(synchronize_session=False)
    )
    for person in people:
        person.name = conversations.ERASED_PERSON
        person.email = person.organisation = person.client_id = None
    await session.flush()
    await _people.prune_orphans(session, project_id, list(ids))


async def _forget_deciders(session: AsyncSession, project_id: int, names: Collection[str]) -> None:
    """Deciders who are no users are named by text; one decision names nobody twice."""
    rows = await session.scalars(
        select(DecisionDecider)
        .join(Decision, Decision.id == DecisionDecider.decision_id)
        .where(
            Decision.project_id == project_id,
            values_in(func.lower(DecisionDecider.name, type_=String), {name.lower() for name in names}),
        )
        .order_by(DecisionDecider.id)
    )
    renamed: set[int] = set()
    for decider in rows.all():
        known = decider.decision_id in renamed or await session.scalar(
            select(DecisionDecider.id).where(
                DecisionDecider.decision_id == decider.decision_id,
                DecisionDecider.name == conversations.ERASED_PERSON,
            )
        )
        if known:
            await session.delete(decider)
        else:
            decider.name = conversations.ERASED_PERSON
            renamed.add(decider.decision_id)
    await session.flush()
