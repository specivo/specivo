"""A reader who could open the restricted meeting and no longer can sees what they would if it were deleted.

The participant of the canary world has notification rows about the two restricted meetings. Once they lose them
(taken out of both, or out of the project), their inbox, unread counts and the row itself answer exactly as after the
meeting's deletion (which takes its rows with it): an existing restricted meeting cannot be told from a deleted
one, nor its activity counted. An agent working for a participant keeps its rows (the positive control).

A meeting turned from ``project`` to ``participants`` makes no former reader with rows: only participants get
rows about a meeting, and they keep it.
"""

from __future__ import annotations

import dataclasses

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member
from specivo.services.permission_service import clear_role_cache
from tests.integration.leak_harness import check, report
from tests.integration.leak_surfaces import SURFACES
from tests.integration.leak_world import PARTICIPANTS, READERS, CanaryWorld
from tests.integration.meeting_world import call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

INBOX = ("notifications.list", "notifications.counts", "notifications.detail")


def _readers() -> tuple:
    """The participant, now hidden, and an agent working for a participant, who still may open the meeting."""
    by_name = {r.name: r for r in READERS}
    return (dataclasses.replace(by_name["participant"], may_open=False), by_name["agent_T"])


async def _inbox_problems(client: AsyncClient, cw: CanaryWorld) -> list[str]:
    by_id = {s.id: s for s in SURFACES}
    problems: list[str] = []
    for sid in INBOX:
        # The flip of ``like_without`` concerns readers without rows; the agent's rows are the control here.
        problems += await check(client, cw, dataclasses.replace(by_id[sid], flip=False), _readers())
    return problems


async def test_a_participant_taken_out_of_the_meeting_finds_their_inbox_as_if_it_were_deleted(
    client: AsyncClient, canary: CanaryWorld
) -> None:
    people = [{"user_id": canary.world.user(n).id} for n in PARTICIPANTS if n != "participant"]
    for number, guests in ((canary.number, [{"external_participant_id": canary.guest_id}]), (canary.media_number, [])):
        resp = await call(
            client, canary.world, "author", "PUT", f"{canary.world.base}{number}/participants/",
            json={"participants": people + guests},
        )  # fmt: skip
        assert resp.status_code == 200, resp.text
    problems = await _inbox_problems(client, canary)
    assert not problems, report(problems)


async def test_a_participant_who_left_the_project_finds_their_inbox_as_if_it_were_deleted(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    await db_session.execute(
        delete(Member).where(
            Member.user_id == canary.world.user("participant").id, Member.project_id == canary.world.project.id
        )
    )
    await db_session.commit()
    clear_role_cache(db_session)
    problems = await _inbox_problems(client, canary)
    assert not problems, report(problems)
