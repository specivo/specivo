"""The sweep catches a broken rule: a harness that cannot fail proves nothing.

Two mutations of the one read rule of meetings (``meeting_visibility._reader_clause``), applied after the canary
world is built:

- it lets every member of the project in, restricted meetings included: the surfaces that go through the rule must
  report canaries reaching the readers who may not open the meeting;
- it lets nobody in: the positive controls must report that the readers who may open the meeting get nothing (the
  trap of a query that returns nothing to everyone, which would pass a pure absence check).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import false, true
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import meeting_visibility
from tests.integration.leak_harness import check
from tests.integration.leak_surfaces import SURFACES
from tests.integration.leak_world import (
    MEETINGS_SOURCE,
    CanaryWorld,
    rules,  # noqa: F401
    upload_dir,  # noqa: F401
)
from tests.integration.passage_link_helpers import RuleRuns

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Surfaces whose answer is built from the rule, one of each kind.
GUARDED = (
    "meetings.list",
    "meetings.detail",
    "meetings.passages",
    "quotes.issue",
    "links.graph",
    "context_pack",
    "glossary.mentions",
    "action_items.project",
    "agenda",
    "decisions.detail",
)


@pytest.fixture
async def canary(client: AsyncClient, db_session: AsyncSession, rules: RuleRuns, upload_dir) -> CanaryWorld:  # noqa: F811
    return await MEETINGS_SOURCE.build(client, db_session, rules)


async def _problems(client: AsyncClient, cw: CanaryWorld) -> dict[str, list[str]]:
    by_surface = {s.id: s for s in SURFACES}
    return {sid: await check(client, cw, by_surface[sid], MEETINGS_SOURCE.readers) for sid in GUARDED}


async def test_a_rule_that_lets_every_member_in_is_reported_on_every_guarded_surface(
    client: AsyncClient, canary: CanaryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean = await _problems(client, canary)
    assert all(not found for found in clean.values()), clean

    async def everyone(*_args: object, **_kwargs: object):
        return true()

    monkeypatch.setattr(meeting_visibility, "_reader_clause", everyone)
    broken = await _problems(client, canary)
    silent = [sid for sid, found in broken.items() if not any("in the body" in p for p in found)]
    assert not silent, f"the sweep did not notice the open rule on: {silent}"


async def test_a_rule_that_lets_nobody_in_fails_the_positive_controls(
    client: AsyncClient, canary: CanaryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nobody(*_args: object, **_kwargs: object):
        return false()

    monkeypatch.setattr(meeting_visibility, "_reader_clause", nobody)
    broken = await _problems(client, canary)
    silent = [sid for sid, found in broken.items() if not any("in the body" not in p for p in found)]
    assert not silent, f"the sweep passed with nobody able to read the meeting, on: {silent}"
