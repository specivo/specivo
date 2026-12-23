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

from specivo.core.config import get_settings
from tests.integration.leak_harness import Surface, check, report
from tests.integration.leak_surfaces import SURFACES
from tests.integration.leak_world import (
    MEETINGS_SOURCE,
    REDACTED,
    CanaryWorld,
    LeakSource,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Sources registered with the sweep: a new source of restricted content adds itself here.
SOURCES: tuple[LeakSource, ...] = (MEETINGS_SOURCE,)


#: Surfaces per test. A test that sends well over 800 requests on the rolled-back connection ends in a
#: ``RecursionError`` at teardown (the savepoint chain gets too deep), so the sweep is cut into chunks; each
#: chunk builds its own canary world.
CHUNK = 5
#: Search surfaces per chunk: every reader spends one search of the per-address budget (60 a minute) on each,
#: so a chunk of more of them runs into 429 wherever the chunk boundaries fall.
SEARCHES_PER_CHUNK = 2


def _is_search(surface: Surface) -> bool:
    return surface.id.startswith(("search.", "web.search"))


@pytest.fixture(autouse=True)
def _no_search_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift the per-IP search budget: a chunk with several search surfaces asks once per reader, from one
    address, and would otherwise hit 429 instead of checking visibility. The budget has its own tests."""
    monkeypatch.setattr(get_settings(), "search_rate_limit_per_minute", 100_000)


def _chunks(kind: str) -> list[tuple[Surface, ...]]:
    chunks: list[list[Surface]] = [[]]
    for surface in (s for s in SURFACES if s.kind == kind):
        current = chunks[-1]
        full = len(current) >= CHUNK or (_is_search(surface) and sum(map(_is_search, current)) >= SEARCHES_PER_CHUNK)
        if full:
            chunks.append(current := [])
        current.append(surface)
    return [tuple(chunk) for chunk in chunks if chunk]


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
