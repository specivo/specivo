"""Fixtures and helpers shared by the scenario tests (consistency, visibility, day boundary, lifecycle).

Not a test module. The fixtures are imported into each test module; the clock helpers freeze the calendar's
"now" at :data:`~tests.integration.scenario_world.NOW` (the pages, the agenda, the feed and the timeline each
read it through the calendar service) and the AI guard makes any model call fail the test.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.services import calendar_service
from tests.integration import scenario_surfaces as surf
from tests.integration.scenario_world import NOW, SECRET, Dates, Scenario, build_scenario, dec, issue


def freeze(monkeypatch: pytest.MonkeyPatch, now: datetime = NOW) -> None:
    """Make *now* the clock of the calendar service and of the timeline."""
    monkeypatch.setattr(calendar_service, "utc_now", lambda: now)
    monkeypatch.setattr("specivo.services.timeline_service.utc_now", lambda: now)


#: The two private issues the sweeps add besides C: one without dates, one with a due date only.
LOOSE_TITLE = "Sealed vendor contract"
DUE_TITLE = "Confidential payroll run"
TITLES = {"c": SECRET, "loose_private": LOOSE_TITLE, "due_private": DUE_TITLE}


async def add_private_extras(db: AsyncSession, sc: Scenario) -> None:
    """Add the two private issues (assigned to Alex) the visibility sweeps look for besides C."""
    sc.add("loose_private", await issue(db, sc, LOOSE_TITLE, None, None, assignee=sc.alex, private=True))
    sc.add("due_private", await issue(db, sc, DUE_TITLE, None, dec(12), assignee=sc.alex, private=True))


def has_key(text: str, key: str) -> bool:
    """Whether *key* is in *text* as a whole word (``DBG-1`` is not in ``DBG-10``)."""
    return re.search(rf"(?<![\w-]){re.escape(key)}(?![\w])", text) is not None


def leaks(text: str, sc: Scenario) -> list[str]:
    """The private issues' keys and titles found in *text*."""
    found = []
    for name, title in TITLES.items():
        if has_key(text, sc.key(name)):
            found.append(sc.key(name))
        if title.lower() in text.lower():
            found.append(title)
    return found


@pytest.fixture
def no_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything calls an embedding model or an AI provider: the scenario needs neither."""

    def refuse(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("the calendar and scheduling features must not call an AI provider or embedding model")

    monkeypatch.setattr("specivo.services.embedding_service.EmbeddingService.generate_embedding", refuse)
    monkeypatch.setattr("specivo.services.llm_client.OpenAICompatibleClient.__init__", refuse)


@pytest.fixture
async def scenario_factory(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, no_ai: None):
    """``await scenario_factory("XYZ")``: the scenario with its own project keys, the clock frozen at NOW."""
    freeze(monkeypatch)

    async def make(prefix: str) -> Scenario:
        return await build_scenario(db_session, prefix)

    return make


async def preview_and_apply(
    client: AsyncClient,
    db: AsyncSession,
    user: User,
    sc: Scenario,
    name: str,
    *,
    due: str | None = None,
    start: str | None = None,
) -> dict[str, Any]:
    """What the reschedule dialog does: preview a change of one issue's dates, then apply it with the plan token.

    Returns the applied plan. The preview must have written nothing (the caller reads the surfaces after).
    """
    change: dict[str, Any] = {"issue": sc.key(name)}
    if due is not None:
        change["due_date"] = due
    if start is not None:
        change["start_date"] = start
    payload = {"changes": [change], "mode": "push"}
    preview = await client.post("/api/v1/scheduling/preview/", json=payload, headers=surf.bearer(user))
    assert preview.status_code == 200, preview.text
    assert preview.json()["applicable"] is True, preview.json()
    applied = await client.post(
        "/api/v1/scheduling/apply/",
        json={**payload, "plan_token": preview.json()["plan_token"]},
        headers=surf.bearer(user),
    )
    assert applied.status_code == 200, applied.text
    body: dict[str, Any] = applied.json()
    # The next read is a new request in production, with no issue of the last one in memory: the MCP tools run
    # on this test's one session, which would otherwise answer from the issues it already holds.
    for held in list(db.identity_map.values()):
        if isinstance(held, Issue):
            db.expire(held)
    return body


async def read_everything(
    client: AsyncClient, db: AsyncSession, user: User, sc: Scenario
) -> dict[str, dict[str, Dates]]:
    """Every surface's reading of the scenario issues, for *user*, each a new request."""
    return {
        "issue API": await surf.issue_api(client, user, sc),
        "agenda REST": await surf.agenda_rest(client, user, sc),
        "agenda page": await surf.agenda_page(client, user, sc),
        "month view": await surf.month_page(client, user, sc),
        "ICS feed": await surf.ics(db, client, user, sc),
        "timeline REST": await surf.timeline_rest(client, user, sc),
        "timeline table": await surf.timeline_table(client, user, sc),
    }


#: The days each surface can show (None: any day).
SHOWN: dict[str, tuple | None] = {"month view": surf.MONTH}


def disagreements(
    seen: dict[str, dict[str, Dates]], expected: dict[str, Dates], *, hidden: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The surfaces whose reading differs from *expected*, with what each showed; empty when they all agree.

    *hidden* names scenario issues the reader may not see: they must be missing from every surface.
    """
    wanted = {name: dates for name, dates in expected.items() if name not in hidden}
    bad: dict[str, Any] = {}
    for surface, got in seen.items():
        want = surf.mask(wanted, SHOWN.get(surface))
        if surface != "issue API":  # the issue API returns every issue; the others list only the dated ones
            want = {name: dates for name, dates in want.items() if dates != (None, None)}
        if got != want:
            names = sorted(set(got) | set(want))
            bad[surface] = {
                n: {"seen": got.get(n), "expected": want.get(n)} for n in names if got.get(n) != want.get(n)
            }
    return bad


__all__ = [
    "DUE_TITLE",
    "LOOSE_TITLE",
    "Scenario",
    "add_private_extras",
    "disagreements",
    "has_key",
    "leaks",
    "preview_and_apply",
    "read_everything",
    "scenario_factory",
]
