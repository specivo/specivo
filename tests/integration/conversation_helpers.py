"""Shared steps of the conversation tests: a transcript import and a meeting with every kind of transcript row."""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.api import TranscriptReviewService, get
from specivo.conversations.schemas.transcript_review import PassageRedactIn
from specivo.models.meeting import Meeting
from specivo.services import acting_principal
from tests.integration.meeting_world import World, add_issue, call, create_meeting
from tests.integration.passage_link_helpers import link

SECRET = "Vault combination 4417"
VTT = (
    b"WEBVTT\n\n"
    b"00:00:01.000 --> 00:00:04.000\n<v Alex Kim>We ship on Friday, see CVC-1.</v>\n\n"
    b"00:00:04.500 --> 00:00:06.000\n<v Priya Nair>Agreed.</v>\n\n"
    + f"00:00:07.000 --> 00:00:09.000\n<v Alex Kim>{SECRET} stays here.</v>\n".encode()
)


async def import_transcript(client: AsyncClient, world: World, number: int, content: bytes = VTT) -> None:
    files = {"file": ("call.vtt", content, "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text


async def meeting_row(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    await db.refresh(meeting)
    return meeting


async def full_transcript(client: AsyncClient, world: World, db: AsyncSession) -> Meeting:
    """A restricted meeting with passages, mapped speakers, split and merge history, a redaction and links."""
    created = await create_meeting(
        client,
        world,
        title="Roadmap",
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}, {"user_id": world.user("deleter").id}],
    )
    number = created["number"]
    await import_transcript(client, world, number)
    base = f"{world.base}{number}"
    speakers = (await call(client, world, "author", "GET", f"{base}/speakers/")).json()["items"]
    alex = next(s for s in speakers if s["label"] == "Alex Kim")
    mapped = await call(
        client, world, "author", "PATCH", f"{base}/speakers/{alex['id']}/", json={"user_id": world.user("author").id}
    )
    assert mapped.status_code == 200, mapped.text
    split = await call(client, world, "author", "POST", f"{base}/passages/1/split/", json={"at": 8})
    assert split.status_code == 200, split.text
    merged = await call(client, world, "author", "POST", f"{base}/passages/1/merge/", json={})
    assert merged.status_code == 200, merged.text
    issue = await add_issue(db, world, "Rollout")
    await db.commit()
    linked = await link(client, world, "author", number, 2, f"{world.project.key}-{issue.sequence_number}")
    assert linked.status_code == 201, linked.text
    meeting = await meeting_row(db, world, number)
    # A redaction is a signed-in person's act (API keys are refused), so it runs through the service.
    with acting_principal.signed_in(world.user("author").id):
        await TranscriptReviewService().redact(
            db, await get(db, meeting.conversation_id), 3, PassageRedactIn(), world.user("author")
        )
    await db.commit()
    return await meeting_row(db, world, number)
