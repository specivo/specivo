"""The privacy flag and the assignee over MCP, for an agent acting for a person (world: ``on_behalf_fields_world``).

``specivo_create_issue`` takes ``is_private``: a value other than the
tracker's default needs ``set_issues_private`` for the person as well
(``for_dana`` gets a tool error, an audit row, and nothing is stored;
``for_alex`` and the autonomous ``loner`` work as before). The recurring
pattern tools take no privacy, so a pattern made over MCP always has its
tracker's default, which needs no permission. A default assignee on a
pattern made by an agent is one its person may name.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue
from specivo.mcp.register.recurring import specivo_create_recurring_pattern
from specivo.models.recurring_pattern import RecurringPattern
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_fields_world import (
    DTSTART,
    World,
    assert_privacy_refusal_audited,
    build_world,
    issues_titled,
    pattern_count,
    refusals,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PRM")


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _reload(db: AsyncSession, w: World) -> None:
    """The failed call rolled the shared session back: load the world's rows again."""
    for row in (w.status, w.priority, *w.trackers.values(), *w.projects.values(), *w.users.values()):
        await db.refresh(row)


def _issue_args(w: World, subject: str, tracker: str, is_private: bool | None) -> dict[str, Any]:
    return {
        "project_key": w.home.key,
        "tracker_id": w.trackers[tracker].id,
        "subject": subject,
        "is_private": is_private,
    }


def _pattern_args(w: World, name: str, tracker: str, **extra: Any) -> dict[str, Any]:
    return {
        "project_key": w.home.key,
        "name": name,
        "template_subject": name,
        "template_tracker_id": w.trackers[tracker].id,
        "freq": "daily",
        "dtstart": DTSTART.isoformat(),
        "creation_lead_time_days": 1,
        **extra,
    }


@pytest.mark.parametrize(("tracker", "is_private"), [("task", True), ("secret", False)])
async def test_create_issue_refuses_a_privacy_other_than_the_default_for_a_person_without_the_permission(
    db_session: AsyncSession, world: World, tracker: str, is_private: bool
) -> None:
    w = world
    with pytest.raises(ToolError) as exc:
        await _call(w, "for_dana", specivo_create_issue, **_issue_args(w, "Hidden", tracker, is_private))
    await _reload(db_session, w)
    assert "may not make this change" in str(exc.value), str(exc.value)
    assert await issues_titled(db_session, w, "Hidden") == []
    await assert_privacy_refusal_audited(db_session, w, "for_dana")


@pytest.mark.parametrize(
    ("who", "tracker", "is_private", "stored"),
    [
        ("for_alex", "task", True, True),
        ("loner", "task", True, True),
        ("for_dana", "task", None, False),
        ("for_dana", "secret", True, True),
    ],
)
async def test_create_issue_allows_the_default_and_a_person_with_the_permission(
    db_session: AsyncSession, world: World, who: str, tracker: str, is_private: bool | None, stored: bool
) -> None:
    w = world
    out = await _call(w, who, specivo_create_issue, **_issue_args(w, "Shown", tracker, is_private))
    assert out.startswith("Created issue"), out
    (issue,) = await issues_titled(db_session, w, "Shown")
    assert issue.is_private is stored
    assert await refusals(db_session, w.user(who)) == []


async def test_a_pattern_over_mcp_takes_its_tracker_default_without_the_permission(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    out = await _call(w, "for_dana", specivo_create_recurring_pattern, **_pattern_args(w, "Secret series", "secret"))
    assert out.startswith("Created recurring pattern"), out
    pattern = await db_session.scalar(select(RecurringPattern).where(RecurringPattern.name == "Secret series"))
    assert pattern is not None and pattern.is_private


@pytest.mark.parametrize(("who", "created"), [("for_alex", True), ("for_priya", False)])
async def test_a_pattern_default_assignee_over_mcp_is_judged_for_the_person(
    db_session: AsyncSession, world: World, who: str, created: bool
) -> None:
    """``for_priya``'s person cannot reach ``home``: it is hidden from the agent before the assignee is looked at."""
    w = world
    args = _pattern_args(w, "Assigned series", "task", template_assigned_to_id=w.user("mate").id)
    if created:
        await _call(w, who, specivo_create_recurring_pattern, **args)
        pattern = await db_session.scalar(select(RecurringPattern).where(RecurringPattern.name == "Assigned series"))
        assert pattern is not None and pattern.template_assigned_to_id == w.user("mate").id
        return
    with pytest.raises(ToolError) as exc:
        await _call(w, who, specivo_create_recurring_pattern, **args)
    await _reload(db_session, w)
    assert "not found" in str(exc.value), str(exc.value)
    assert await pattern_count(db_session, w) == 0
    rows = await refusals(db_session, w.user(who))
    assert rows and {(row.project_id, row.permission) for row in rows} == {(w.home.id, None)}
