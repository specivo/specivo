"""``PassageLinkService.unlink_target``: remove a passage's links to one target, named by its ref.

The links are made over REST as non-admin users (``meeting_world``); the
removal runs through the service, as the MCP tool calls it.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.services.passage_link_service import PassageLinkService
from tests.integration.meeting_world import World, add_issue, build_world, create_meeting
from tests.integration.passage_link_helpers import RuleRuns, import_transcript, link, stored_part

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (("Alex Kim", "The rollout plan needs one more review."), ("Nok Sriwan", "Agreed, before Friday."))


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    RuleRuns(monkeypatch)
    return await build_world(db_session, "PLU")


async def _meeting(client: AsyncClient, db: AsyncSession, w: World) -> Meeting:
    number = int((await create_meeting(client, w))["number"])
    assert (await import_transcript(client, w, number, *CUES)).status_code == 201
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == number))
    assert meeting is not None
    return meeting


async def _stored(db: AsyncSession, meeting: Meeting) -> list[tuple[int, str, bool]]:
    rows = list(
        await db.scalars(
            select(PassageLink)
            .where(PassageLink.conversation_id == meeting.conversation_id)
            .execution_options(populate_existing=True)
        )
    )
    out = [((await stored_part(db, r.id)).passage_number, r.link_type, r.rejected_at is not None) for r in rows]
    return sorted(out)


async def test_it_removes_every_type_or_one_and_a_repeat_removes_nothing(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await _meeting(client, db_session, world)
    await add_issue(db_session, world, "Rollout")
    for passage, link_type in ((1, "discussed"), (1, "action_for"), (2, "discussed")):
        resp = await link(client, world, "author", meeting.number, passage, "PLU-1", link_type=link_type)
        assert resp.status_code == 201, resp.text
    service, author = PassageLinkService(), world.user("author")
    assert await service.unlink_target(db_session, meeting, 1, "PLU-1", author, "action_for") == 1
    assert await _stored(db_session, meeting) == [(1, "discussed", False), (2, "discussed", False)]
    assert await service.unlink_target(db_session, meeting, 1, "PLU-1", author) == 1
    assert await service.unlink_target(db_session, meeting, 1, "PLU-1", author) == 0
    assert await _stored(db_session, meeting) == [(2, "discussed", False)]


async def test_it_keeps_rejected_suggestions_and_checks_the_target(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await _meeting(client, db_session, world)
    await add_issue(db_session, world, "Rollout")
    hidden = await add_issue(db_session, world, "Private plan", private_by="manager")
    resp = await link(client, world, "author", meeting.number, 1, "PLU-1")
    assert resp.status_code == 201, resp.text
    stored = await db_session.scalar(select(PassageLink).where(PassageLink.conversation_id == meeting.conversation_id))
    assert stored is not None
    stored.rejected_at = stored.created_at
    await db_session.commit()
    service = PassageLinkService()
    assert await service.unlink_target(db_session, meeting, 1, "PLU-1", world.user("author")) == 0
    assert await _stored(db_session, meeting) == [(1, "discussed", True)]
    with pytest.raises(NotFoundError):
        await service.unlink_target(db_session, meeting, 1, f"PLU-{hidden.sequence_number}", world.user("author"))
    # Needs edit_issues on the target, as a link does.
    with pytest.raises(PermissionDeniedError):
        await service.unlink_target(db_session, meeting, 1, "PLU-1", world.user("meeting_only"))
