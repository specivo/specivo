"""Recurring pattern writes over MCP by an agent acting for a person (world: ``on_behalf_recurring_world``).

The tools reach the pattern service's "on behalf of" guard, authenticated by
API key as a real client is. ``for_dana`` (person without ``manage_recurring_tasks``) gets the guard's tool
error for every write, ``for_priya`` (person outside ``home``) "not found" (an
agent reaches only the projects its person reaches); both are audited and
nothing is stored. ``for_alex`` (for a member) and ``loner``
(autonomous) work as before. Taking a series over follows the same rule. An
agent's update of someone else's pattern makes it the last writer, checked for
its person at generation. A skip leaves a generated issue the agent itself
cannot see (even when its person can) and removes one it can see. A series
an agent saved for one person is skipped after the agent is moved to another
(``on_behalf_of_reassigned``, listed to managers) and resumes for the new
person once the agent saves it again or takes it over.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.recurring import (
    specivo_create_recurring_pattern,
    specivo_delete_recurring_pattern,
    specivo_skip_recurrence_occurrence,
    specivo_take_over_recurring_pattern,
    specivo_update_recurring_pattern,
)
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    World,
    build_world,
    exceptions_of,
    issues_of,
    leave,
    pattern_count,
    refusals,
    stored_pattern,
)
from tests.integration.on_behalf_rest import audited_permissions, refusal_text

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ORM")


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _reload(db: AsyncSession, w: World) -> None:
    """The failed call rolled the shared session back: load the world's rows again."""
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)


async def _refused(db: AsyncSession, w: World, who: str, tool: Tool, **kwargs: Any) -> None:
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    await _reload(db, w)
    assert refusal_text(who) in str(exc.value), str(exc.value)


def _create_args(w: World, name: str) -> dict[str, Any]:
    return {
        "project_key": w.home.key,
        "name": name,
        "template_subject": name,
        "template_tracker_id": w.tracker.id,
        "freq": "daily",
        "dtstart": DTSTART.isoformat(),
        "creation_lead_time_days": 1,
    }


@pytest.mark.parametrize("who", ["for_priya", "for_dana"])
async def test_pattern_writes_are_refused_when_the_person_may_not_manage_recurring_tasks(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    home, pid = w.home.key, w.pattern_id
    await _refused(db_session, w, who, specivo_create_recurring_pattern, **_create_args(w, "By agent"))
    await _refused(db_session, w, who, specivo_update_recurring_pattern, project_key=home, pattern_id=pid, name="X")
    await _refused(
        db_session,
        w,
        who,
        specivo_skip_recurrence_occurrence,
        project_key=home,
        pattern_id=pid,
        occurrence_at=DTSTART.isoformat(),
    )
    await _refused(db_session, w, who, specivo_delete_recurring_pattern, project_key=home, pattern_id=pid)

    assert await pattern_count(db_session, w.home) == 1
    stored = await stored_pattern(db_session, pid)
    assert stored is not None and stored.name == "Daily check"
    assert await exceptions_of(db_session, pid) == []
    rows = await refusals(db_session, w.user(who))
    assert rows and {row.permission for row in rows} == audited_permissions(who, "manage_recurring_tasks")


@pytest.mark.parametrize("who", ["for_alex", "loner"])
async def test_pattern_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    home, pid = w.home.key, w.pattern_id
    out = await _call(w, who, specivo_create_recurring_pattern, **_create_args(w, f"By {who}"))
    assert out.startswith("Created recurring pattern"), out
    assert await pattern_count(db_session, w.home) == 2
    await _call(w, who, specivo_update_recurring_pattern, project_key=home, pattern_id=pid, name="Renamed")
    await _call(
        w, who, specivo_skip_recurrence_occurrence, project_key=home, pattern_id=pid, occurrence_at=DTSTART.isoformat()
    )
    assert [(e.kind, e.reason) for e in await exceptions_of(db_session, pid)] == [("skip", None)]
    stored = await stored_pattern(db_session, pid)
    assert stored is not None and stored.name == "Renamed"
    await _call(w, who, specivo_delete_recurring_pattern, project_key=home, pattern_id=pid)
    assert await stored_pattern(db_session, pid) is None


@pytest.mark.parametrize("who", ["for_priya", "for_dana"])
async def test_take_over_is_refused_when_the_person_may_not_manage_recurring_tasks(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _refused(
        db_session, w, who, specivo_take_over_recurring_pattern, project_key=w.home.key, pattern_id=w.pattern_id
    )
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.author_id == w.user("alex").id
    assert await refusals(db_session, w.user(who))


@pytest.mark.parametrize("who", ["for_alex", "loner"])
async def test_take_over_makes_the_caller_the_author(db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    args = {"project_key": w.home.key, "pattern_id": w.pattern_id}
    out = await _call(w, who, specivo_take_over_recurring_pattern, **args)
    assert out.startswith("You are now the author"), out
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.author_id == w.user(who).id
    again = await _call(w, who, specivo_take_over_recurring_pattern, **args)
    assert again.startswith("You are already the author"), again
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == w.user(who).id, SecurityAuditLog.event_type == "recurring_pattern_taken_over"
    )
    [row] = list(await db_session.scalars(stmt))
    assert row.details == {"previous_author_id": w.user("alex").id, "previous_author_person_id": None}


async def test_an_agents_update_of_someone_elses_pattern_is_checked_for_its_person(
    db_session: AsyncSession, world: World
) -> None:
    """The author stays; the agent is the last writer, so its person's loss of access stops the series."""
    w = world
    args = {"project_key": w.home.key, "pattern_id": w.pattern_id}
    await _call(w, "for_sam", specivo_update_recurring_pattern, **args, template_subject="Rewritten")
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None
    assert (stored.author_id, stored.last_written_by_id) == (w.user("alex").id, w.user("for_sam").id)

    await leave(db_session, w.user("sam"), w.home)
    created = await RecurringPatternService().materialize(db_session, stored, DTSTART + timedelta(hours=1))
    await db_session.commit()
    assert created == []
    assert [(e.reason, e.missing_permission) for e in await exceptions_of(db_session, w.pattern_id)] == [
        ("on_behalf_of_not_permitted", "add_issues")
    ]


@pytest.mark.parametrize("who", ["for_alex", "loner"])
async def test_skip_leaves_a_generated_issue_the_agent_cannot_see(
    db_session: AsyncSession, world: World, who: str
) -> None:
    """The issue is private to ``alex``: an agent's own roles do not see it, even when its person does."""
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db_session, pattern, DTSTART)
    issue = (await issues_of(db_session, w.pattern_id))[0]
    issue.is_private = True
    await db_session.commit()

    out = await _call(
        w,
        who,
        specivo_skip_recurrence_occurrence,
        project_key=w.home.key,
        pattern_id=w.pattern_id,
        occurrence_at=DTSTART.isoformat(),
    )
    assert out.startswith("Skipped occurrence"), out
    assert issue.id in [i.id for i in await issues_of(db_session, w.pattern_id)]
    assert [e.kind for e in await exceptions_of(db_session, w.pattern_id)] == ["skip"]


async def test_skip_removes_a_generated_issue_the_agent_can_see(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db_session, pattern, DTSTART)
    await db_session.commit()
    issue = (await issues_of(db_session, w.pattern_id))[0]

    await _call(
        w,
        "for_alex",
        specivo_skip_recurrence_occurrence,
        project_key=w.home.key,
        pattern_id=w.pattern_id,
        occurrence_at=DTSTART.isoformat(),
    )
    assert issue.id not in [i.id for i in await issues_of(db_session, w.pattern_id)]


# ---------------------------------------------------------------------------
# The person a save records
# ---------------------------------------------------------------------------


async def _moved_series(db: AsyncSession, w: World) -> int:
    """A series ``for_alex`` created over MCP for alex, then ``for_alex`` moved to sam and one run skipped."""
    out = await _call(w, "for_alex", specivo_create_recurring_pattern, **_create_args(w, "Moved"))
    pattern_id = int(out.split("(ID: ")[1].split(")")[0])
    w.user("for_alex").works_for_id = w.user("sam").id
    await db.commit()
    stored = await stored_pattern(db, pattern_id)
    assert stored is not None and stored.author_person_id == w.user("alex").id
    created = await RecurringPatternService().materialize(db, stored, DTSTART + timedelta(hours=1))
    await db.commit()
    assert created == []
    return pattern_id


async def test_a_moved_agents_skips_are_listed_with_the_reason(db_session: AsyncSession, world: World) -> None:
    from specivo.mcp.tools import _list_recurrence_occurrences

    w = world
    pattern_id = await _moved_series(db_session, w)

    out = await _list_recurrence_occurrences(db_session, w.user("alex"), w.home.key, pattern_id)
    _upcoming, skipped = out.split("Skipped occurrences")
    assert f"  {DTSTART.isoformat()}  on_behalf_of_reassigned" in skipped
    out = await _list_recurrence_occurrences(db_session, w.user("dana"), w.home.key, pattern_id)
    assert "on_behalf_of_reassigned" not in out


@pytest.mark.parametrize("how", ["update", "take_over"])
async def test_a_moved_agent_saving_again_over_mcp_resumes_for_its_new_person(
    db_session: AsyncSession, world: World, how: str
) -> None:
    w = world
    pattern_id = await _moved_series(db_session, w)
    args = {"project_key": w.home.key, "pattern_id": pattern_id}
    if how == "update":
        await _call(w, "for_alex", specivo_update_recurring_pattern, **args, name="Saved again")
    else:
        out = await _call(w, "for_alex", specivo_take_over_recurring_pattern, **args)
        assert out.startswith("You are now the author"), out

    stored = await stored_pattern(db_session, pattern_id)
    assert stored is not None and stored.author_person_id == w.user("sam").id
    created = await RecurringPatternService().materialize(db_session, stored, DTSTART + timedelta(hours=1))
    await db_session.commit()
    assert [(i.author_id, i.on_behalf_of_id) for i in created] == [(w.user("for_alex").id, w.user("sam").id)]
