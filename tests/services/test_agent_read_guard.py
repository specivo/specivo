"""``agent_read_guard``: a read gated on a write permission binds an agent to its person.

World: ``on_behalf_writes_world``. ``dana`` reads ``home``; her agent
``for_dana`` is given ``manage_recurring_tasks`` there, ``alex`` and his agent
both hold it, ``loner`` works for nobody. Why the recurring generator skipped
an occurrence (``recurring_skip_reasons.may_see_skip_detail``, used by the
REST and MCP occurrence lists) is a widening on that permission.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import acting_principal, agent_read_guard
from specivo.services.acting_principal import ActingPrincipal, OnBehalfOfError
from specivo.services.permission_service import Permission
from specivo.services.recurring_skip_reasons import may_see_skip_detail
from tests.integration.on_behalf_writes_world import REFUSED, World, build_world, grant, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

RECURRING = Permission.MANAGE_RECURRING_TASKS


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "ARG")
    for who in ("alex", "for_alex", "for_dana", "loner"):
        await grant(db_session, w, who, "home", ["add_issues", "manage_recurring_tasks"])
    return w


@contextmanager
def _as_agent(w: World, who: str) -> Iterator[None]:
    """Run a block as *who*'s API key call: the principal ``acting_principal.resolve`` would give."""
    account = w.user(who)
    principal = ActingPrincipal(
        actor_id=account.id,
        api_key_id=1,
        on_behalf_of_id=account.works_for_id,
        autonomous=account.works_for_id is None,
    )
    with acting_principal.bound(principal):
        yield


@pytest.mark.parametrize(("who", "expected"), [("for_alex", True), ("loner", True), ("for_dana", False)])
async def test_skip_detail_follows_the_agents_person(
    db_session: AsyncSession, world: World, who: str, expected: bool
) -> None:
    w = world
    with _as_agent(w, who):
        assert await may_see_skip_detail(db_session, w.user(who), w.home.id) is expected
    assert await refusals(db_session, w.user(who)) == []


async def test_a_person_and_a_signed_in_session_are_not_bound(db_session: AsyncSession, world: World) -> None:
    w = world
    assert await may_see_skip_detail(db_session, w.user("alex"), w.home.id) is True
    assert await may_see_skip_detail(db_session, w.user("dana"), w.home.id) is False
    # Without a principal an account is judged by its own roles (no request through a key).
    assert await may_see_skip_detail(db_session, w.user("for_dana"), w.home.id) is True


async def test_require_refuses_and_audits_when_the_person_lacks_the_permission(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    with _as_agent(w, "for_dana"), pytest.raises(OnBehalfOfError) as exc:
        await agent_read_guard.require(db_session, w.user("for_dana"), RECURRING, w.home.id)
    assert exc.value.code == REFUSED and exc.value.status_code == 403
    rows = await refusals(db_session, w.user("for_dana"))
    assert {(r.project_id, r.permission, r.details["reason"]) for r in rows} == {
        (w.home.id, "manage_recurring_tasks", REFUSED)
    }
    with _as_agent(w, "for_alex"):
        await agent_read_guard.require(db_session, w.user("for_alex"), RECURRING, w.home.id)


async def test_a_read_permission_is_left_to_check_permission(db_session: AsyncSession, world: World) -> None:
    """``view_*`` permissions bind inside ``check_permission``; the guard adds nothing for them."""
    w = world
    with _as_agent(w, "for_priya"):
        await agent_read_guard.require(db_session, w.user("for_priya"), Permission.VIEW_ISSUES, w.home.id)
        assert await agent_read_guard.holds(db_session, w.user("for_priya"), Permission.VIEW_ISSUES, w.home.id) is False
    assert await refusals(db_session, w.user("for_priya")) == []
