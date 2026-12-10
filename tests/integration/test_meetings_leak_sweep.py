"""The leak sweep over every read surface of the meetings area, for every kind of reader.

The fixture is the canary world (``leak_world``): a restricted meeting whose title, location, agenda, notes,
guest, speaker, passages, revision, decision source, action item, recording and excerpt each carry a unique
``CANARY-...`` string. The surfaces are the data in ``leak_surfaces`` (the list is in its docstring); the
readers are ``leak_world.READERS``, all non-admin. The runner (``leak_harness``) asserts, per surface:

- a reader who may not open the meeting gets no canary and no meeting ref anywhere in the body or headers;
- the same call shows its canaries (and a count of at least one) to a reader who may open it;
- counts differ by exactly what the restricted meeting contributes;
- the refusal of an existing restricted meeting equals the answer for a missing one.

One test per kind of request (API, web, calendar feed) collects every broken expectation of every surface
and reports them together.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.leak_harness import Surface, check, report
from tests.integration.leak_surfaces import SURFACES
from tests.integration.leak_world import (
    MEETINGS_SOURCE,
    REDACTED,
    CanaryWorld,
    LeakSource,
    rules,  # noqa: F401
    upload_dir,  # noqa: F401
)
from tests.integration.passage_link_helpers import RuleRuns

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Sources registered with the sweep: a new source of restricted content adds itself here.
SOURCES: tuple[LeakSource, ...] = (MEETINGS_SOURCE,)


@pytest.fixture
async def canary(client: AsyncClient, db_session: AsyncSession, rules: RuleRuns, upload_dir) -> CanaryWorld:  # noqa: F811
    return await MEETINGS_SOURCE.build(client, db_session, rules)


#: Surfaces per test. A test that sends well over 800 requests on the rolled-back connection ends in a
#: ``RecursionError`` at teardown (the savepoint chain gets too deep), so the sweep is cut into chunks; each
#: chunk builds its own canary world.
CHUNK = 5


def _chunks(kind: str) -> list[tuple[Surface, ...]]:
    surfaces = tuple(s for s in SURFACES if s.kind == kind)
    return [surfaces[i : i + CHUNK] for i in range(0, len(surfaces), CHUNK)]


def _ids(chunk: tuple[Surface, ...]) -> str:
    return f"{chunk[0].id}..{chunk[-1].id}"


async def _sweep(client: AsyncClient, cw: CanaryWorld, chunk: tuple[Surface, ...], source: LeakSource) -> None:
    problems: list[str] = []
    for surface in chunk:
        problems += await check(client, cw, surface, source.readers, never=(REDACTED,))
    assert not problems, report(problems)


@pytest.mark.parametrize("chunk", _chunks("api"), ids=_ids)
async def test_no_api_surface_leaks_the_restricted_meeting(
    client: AsyncClient, canary: CanaryWorld, chunk: tuple[Surface, ...]
) -> None:
    await _sweep(client, canary, chunk, MEETINGS_SOURCE)


@pytest.mark.parametrize("chunk", _chunks("web"), ids=_ids)
async def test_no_web_page_leaks_the_restricted_meeting(
    client: AsyncClient, canary: CanaryWorld, chunk: tuple[Surface, ...]
) -> None:
    await _sweep(client, canary, chunk, MEETINGS_SOURCE)


async def test_no_calendar_feed_leaks_the_restricted_meeting(client: AsyncClient, canary: CanaryWorld) -> None:
    await _sweep(client, canary, tuple(s for s in SURFACES if s.kind == "ics"), MEETINGS_SOURCE)
