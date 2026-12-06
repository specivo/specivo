"""The MCP side of the consistency journey and the visibility sweep: ``specivo_agenda`` and ``specivo_reschedule``.

The scenario is :mod:`tests.integration.scenario_world`. The agenda text is parsed the way an agent reads it
(a heading per day, then ``due`` and ``start`` lines); the JSON form is read as well and must say the same.
Alex (Bangkok) and Priya (UTC, may not see the private issue) use real API keys. Serial: the MCP tools share
process-global state.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import date

import pytest
from httpx import AsyncClient
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.agenda import specivo_agenda
from specivo.mcp.register.scheduling import specivo_reschedule
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from tests.integration import scenario_surfaces as surf
from tests.integration.scenario_support import (  # noqa: F401
    disagreements,
    no_ai,
    preview_and_apply,
    read_everything,
    scenario_factory,
)
from tests.integration.scenario_world import AFTER, BEFORE, SECRET, Dates, Scenario, dec, issue
from tests.integration.test_calendar_visibility_sweep import DUE_TITLE, LOOSE_TITLE, leaks

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine"),
]

_DAY = re.compile(r"^(\d{4}-\d{2}-\d{2}) \w{3}$")
_LINE = re.compile(r"^  (due|start)\s+(\S+-\d+) ")


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest.fixture
async def sc(scenario_factory, use_test_session: None, db_session: AsyncSession) -> Scenario:  # noqa: F811
    sc: Scenario = await scenario_factory("SMC")
    sc.add("loose_private", await issue(db_session, sc, LOOSE_TITLE, None, None, assignee=sc.alex, private=True))
    sc.add("due_private", await issue(db_session, sc, DUE_TITLE, None, dec(12), assignee=sc.alex, private=True))
    return sc


async def as_user(db: AsyncSession, user: User) -> None:
    _key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    await db.commit()
    mcp_raw_key_var.set(raw)


async def agenda_text(db: AsyncSession, user: User, sc: Scenario, **kwargs) -> str:
    await as_user(db, user)
    return await specivo_agenda(since=surf.SINCE, until=surf.UNTIL, scope=f"project:{sc.home.key}", **kwargs)


def text_dates(text: str, sc: Scenario) -> dict[str, Dates]:
    """What the text says: a day heading, then ``due KEY ...`` and ``start KEY ...`` lines."""
    rows: list[tuple[str, str, date]] = []
    day: date | None = None
    for line in text.splitlines():
        head = _DAY.match(line)
        if head:
            day = date.fromisoformat(head.group(1))
            continue
        item = _LINE.match(line)
        if item and day is not None:
            rows.append((item.group(2), item.group(1), day))
    return surf._fold(rows, sc)


def expected(after: bool, hidden: tuple[str, ...] = ()) -> dict[str, Dates]:
    """The dated issues each reader may see; the extra private issue with a due date is Alex's alone."""
    dates = {**(AFTER if after else BEFORE), "due_private": (None, dec(12))}
    return {n: d for n, d in dates.items() if d != (None, None) and n not in hidden and n not in _hidden_of(hidden)}


def _hidden_of(hidden: tuple[str, ...]) -> tuple[str, ...]:
    return ("due_private",) if hidden else ()


@pytest.mark.parametrize("who", ["alex", "priya"])
async def test_the_agenda_tool_says_the_dates_of_the_change_in_text_and_in_json(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario, who: str
) -> None:
    user = getattr(sc, who)
    hidden = ("c",) if who == "priya" else ()
    await as_user(db_session, user)
    before = text_dates(await agenda_text(db_session, user, sc), sc)
    assert before == expected(False, hidden)

    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")

    text = await agenda_text(db_session, user, sc)
    as_json = await agenda_text(db_session, user, sc, format="json")
    assert text_dates(text, sc) == expected(True, hidden)
    assert surf.agenda_dates(json.loads(as_json), sc) == expected(True, hidden)
    assert text_dates(text, sc) != before
    # The chain issues pushed past version 1.4.0 (1 December) carry the marker in the text an agent reads.
    for name in ("a", "b"):
        lines = [line for line in text.splitlines() if f" {sc.key(name)} " in line and "due " in line[:8]]
        assert any("!due_after_version(1.4.0: 2026-12-01)" in line for line in lines), (name, lines)
    assert not any(f" {sc.key('d')} " in line and "due_after_version" in line for line in text.splitlines())


async def test_the_default_window_starts_on_the_callers_today(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """At 18:30Z the tool's header says today is 3 December for Alex and 2 December for Priya."""
    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")
    headers = {}
    for user in (sc.alex, sc.priya):
        await as_user(db_session, user)
        headers[user.login] = (await specivo_agenda(scope=f"project:{sc.home.key}")).splitlines()[0]

    assert ", Asia/Bangkok, today 2026-12-03:" in headers[sc.alex.login]
    assert headers[sc.alex.login].startswith("Agenda (project:") and "2026-12-03.." in headers[sc.alex.login]
    assert ", UTC, today 2026-12-02:" in headers[sc.priya.login]
    assert "2026-12-02.." in headers[sc.priya.login]


async def test_the_agenda_tool_never_names_the_private_issues_to_the_reader_who_may_not_see_them(
    db_session: AsyncSession, sc: Scenario
) -> None:
    for user, may_see in ((sc.alex, True), (sc.priya, False)):
        await as_user(db_session, user)
        answers = {}
        for scope in (f"project:{sc.home.key}", "me", f"user:{sc.alex.login}"):
            for fmt in ("text", "json"):
                answers[f"{scope} {fmt}"] = await specivo_agenda(
                    since=surf.SINCE,
                    until=surf.UNTIL,
                    scope=scope,
                    kinds=["issue_due", "issue_start", "issue_span", "version", "sprint", "recurring"],
                    format=fmt,
                )
        found = {name: leaks(text, sc) for name, text in answers.items() if leaks(text, sc)}
        if may_see:  # the positive control: the same sweep finds the private issues where they are allowed
            assert sc.key("c") in answers[f"project:{sc.home.key} text"]
            assert SECRET in answers[f"project:{sc.home.key} json"]
            assert DUE_TITLE in answers[f"user:{sc.alex.login} text"]
        else:
            assert found == {}, user.login
            assert sc.key("b") in answers[f"project:{sc.home.key} text"]


async def test_a_dry_run_through_the_hidden_issue_counts_it_and_the_apply_is_refused_without_naming_it(
    db_session: AsyncSession, sc: Scenario
) -> None:
    await as_user(db_session, sc.priya)

    preview = await specivo_reschedule(issue_ref=sc.key("a"), due_date="2026-12-02")

    assert leaks(preview, sc) == []
    assert re.search(r"hidden", preview, re.IGNORECASE), preview
    token = next(line for line in preview.splitlines() if line.startswith("plan_token: ")).removeprefix("plan_token: ")
    with pytest.raises(ToolError) as refused:
        await specivo_reschedule(issue_ref=sc.key("a"), due_date="2026-12-02", dry_run=False, plan_token=token)
    assert leaks(str(refused.value), sc) == []


async def test_a_change_made_over_mcp_reads_the_same_on_rest_and_on_the_pages(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """The agent's own door: dry run, apply with the token, then every other surface reads the same dates."""
    await as_user(db_session, sc.alex)
    preview = await specivo_reschedule(issue_ref=sc.key("a"), due_date="2026-12-02")
    token = next(line for line in preview.splitlines() if line.startswith("plan_token: ")).removeprefix("plan_token: ")
    await specivo_reschedule(issue_ref=sc.key("a"), due_date="2026-12-02", dry_run=False, plan_token=token)

    seen = await read_everything(client, db_session, sc.alex, sc)
    assert disagreements(seen, {**AFTER, **_loose()}) == {}
    assert text_dates(await agenda_text(db_session, sc.alex, sc), sc) == expected(True)


def _loose() -> dict[str, Dates]:
    return {"loose_private": (None, None), "due_private": (None, dec(12))}
