"""The agent cases of the leak suite that change the world between two reads.

On top of the readers of the sweep (a participant account working for a non-participant, for a participant, for
nobody and for an administrator; a non-participant account working for a participant):

- the person is added to the meeting mid-test: the agent that works for them reads, on every guarded surface, with
  nothing cached; the person is removed again and the agent is refused again;
- the person is deactivated: every call of the agent, on every API surface, is refused with 403
  ``on_behalf_of_inactive`` and carries no canary (an open surface included), and its calendar feed answers as
  a feed that does not exist.
"""

from __future__ import annotations

import dataclasses

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.leak_harness import check, request
from tests.integration.leak_surfaces import SURFACES
from tests.integration.leak_world import (
    CANARIES,
    PARTICIPANTS,
    READERS,
    CanaryWorld,
    Reader,
)
from tests.integration.meeting_world import call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Surfaces that read the one meeting, so adding its person to it changes only what that person's readers get.
DYNAMIC = (
    "meetings.detail",
    "meetings.passages",
    "meetings.revisions",
    "quotes.issue",
    "links.graph",
    "context_pack",
    "glossary.mentions",
    "decisions.detail",
    "meetings.excerpts",
)


async def _set_participants(client: AsyncClient, cw: CanaryWorld, extra: tuple[str, ...]) -> None:
    people = [{"user_id": cw.world.user(n).id} for n in (*PARTICIPANTS, *extra)]
    people.append({"external_participant_id": cw.guest_id})
    resp = await call(
        client, cw.world, "author", "PUT", f"{cw.world.base}{cw.number}/participants/", json={"participants": people}
    )
    assert resp.status_code == 200, resp.text


def _flipped(*names: str) -> tuple[Reader, ...]:
    """The readers of the sweep, with *names* now allowed to open the meeting."""
    return tuple(dataclasses.replace(r, may_open=True) if r.name in names else r for r in READERS)


async def _check(client: AsyncClient, cw: CanaryWorld, readers: tuple[Reader, ...]) -> list[str]:
    by_surface = {s.id: s for s in SURFACES}
    problems: list[str] = []
    for sid in DYNAMIC:
        problems += await check(client, cw, by_surface[sid], readers)
    return problems


async def test_an_agent_follows_its_person_joining_and_leaving_the_meeting_on_every_guarded_surface(
    client: AsyncClient, canary: CanaryWorld
) -> None:
    assert await _check(client, canary, READERS) == []
    await _set_participants(client, canary, ("member",))
    # ``member`` (the person) and ``agent`` (S, which works for them) may now open it; nothing else changed.
    joined = await _check(client, canary, _flipped("member", "agent_S"))
    assert joined == [], joined
    await _set_participants(client, canary, ())
    assert await _check(client, canary, READERS) == []


async def test_an_agent_whose_person_is_deactivated_is_refused_everywhere(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    person = canary.world.user("member")
    person.status = "deactivated"
    await db_session.commit()
    agent_s = next(r for r in READERS if r.name == "agent_S")
    problems: list[str] = []
    for surface in (*(s for s in SURFACES if s.kind == "api"),):
        resp = await request(client, canary, agent_s, surface)
        assert resp is not None
        where = f"[{surface.id}]"
        if resp.status_code != 403 or "on_behalf_of_inactive" not in resp.text:
            problems.append(f"{where}: {resp.status_code} {resp.text[:120]!r}")
        problems += [f"{where}: {s!r} in the body" for s in canary.forbidden if s in resp.text]
    # Its calendar feed reads for the person too: gone with them, as for a feed that does not exist.
    feed = await client.get(f"/calendar/feeds/{canary.feeds['agent']}.ics")
    missing = await client.get(f"/calendar/feeds/{canary.feeds['agent'][:-4]}zzzz.ics")
    if (feed.status_code, feed.content) != (missing.status_code, missing.content):
        problems.append(f"[ics.feed] {feed.status_code} {feed.text[:120]!r}, a missing feed: {missing.status_code}")
    assert not problems, "\n".join(problems)


async def test_the_request_canary_is_there_for_who_may_see_it(client: AsyncClient, canary: CanaryWorld) -> None:
    """Without this, a world whose request nobody sees would pass every sweep."""
    client_name = CANARIES["request_client"]
    for who, shown in (("author", True), ("autonomous", False)):
        feed = await client.get(f"/calendar/feeds/{canary.feeds[who]}.ics")
        assert feed.status_code == 200
        assert (client_name in feed.text.replace("\r\n ", "")) is shown, who
